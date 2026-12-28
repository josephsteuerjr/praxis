"""Deterministic capacity, role and dispatch checks. No process or model calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import forge
import forge_capacity as cap
import forge_swarm as swarm
import forge_mesh as mesh
import test_forge_coordination_2610 as fixture


class Memory(unittest.TestCase):
    def test_tightest_visible_cgroup_and_host_reserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'self').mkdir()
            (root/'self/cgroup').write_text('0::/slice/child\n')
            (root/'meminfo').write_text('MemTotal: 10485760 kB\nMemAvailable: 5242880 kB\n')
            (root/'slice/child').mkdir(parents=True)
            (root/'memory.max').write_text('max')
            for path, used in [(root/'slice', 800), (root/'slice/child', 100)]:
                (path/'memory.max').write_text(str(1024 * cap.MIB))
                (path/'memory.current').write_text(str(used * cap.MIB))
            self.assertEqual(cap._linux_room(root, root), 96 * cap.MIB)
            (root/'slice/memory.current').write_text(str(1025 * cap.MIB))
            self.assertEqual(cap._linux_room(root, root), 0)
            (root/'slice/memory.max').write_text('max')
            (root/'slice/child/memory.max').write_text('max')
            self.assertEqual(cap._linux_room(root, root), 4096 * cap.MIB)

    def test_cold_starts_and_resident_credit(self):
        with mock.patch.object(cap, 'room_bytes', return_value=cap.START_BYTES):
            self.assertEqual(cap.launch_reason([]), '')
            self.assertTrue(cap.launch_reason([{}]))
            with mock.patch.object(cap, '_rss', return_value=cap.START_BYTES):
                self.assertEqual(cap.launch_reason([{}]), '')
        with mock.patch.object(cap, 'room_bytes', side_effect=OSError):
            self.assertIn('unavailable', cap.launch_reason([]))


class Admission(unittest.TestCase):
    patch = fixture.Coordination.patch
    unit = fixture.Coordination.unit

    def setUp(self):
        fixture.Coordination.setUp(self)
        self.room = mock.Mock(return_value=100 * cap.START_BYTES)
        self.patch_memory = mock.patch.object(cap, 'room_bytes', self.room)
        self.patch_memory.start()
        self.addCleanup(self.patch_memory.stop)

    def graph(self):
        return swarm.load(self.directory)

    def plan(self, count, **kw):
        rows = [dict(id=f'a{i}', role='scout', brief='read') for i in range(count)]
        return forge.swarm(self.tid, 'plan', plan=json.dumps(rows), **kw)

    def test_recipes_preview_edit_and_start(self):
        for name, count in [('jury', 3), ('trace', 4), ('studio', 5)]:
            spec = json.dumps(dict(team=name, brief='Ω input'))
            rows = json.loads(forge.swarm(self.tid, 'cast', plan=spec))
            self.assertEqual(len({n['id'] for n in rows}), count)
            self.assertEqual(len({n['brief'] for n in rows}), count)
            self.assertTrue(all('Ω input' in n['brief'] and n['role'] != 'worker' for n in rows))
            self.assertFalse(self.graph())
        for bad in [dict(team='unknown',brief='x'), dict(team='studio',brief=' '),
                    dict(team='studio',brief='x',nodes=[]),dict(team='studio',brief='x',model='m')]:
            with self.assertRaises(ValueError):
                swarm.create(self.directory, bad)
        rows.append(dict(rows[0], id='designer-3', brief='custom third view'))
        forge.swarm(self.tid, 'plan', plan=json.dumps(rows))
        self.assertEqual(self.spawn.call_count, 0)
        forge.swarm(self.tid, 'start')
        self.assertEqual(self.spawn.call_count, 6)
        self.assertEqual(self.graph()['nodes'][-1]['brief'], 'custom third view')

    def test_auto_and_explicit_width(self):
        for invalid in [True, -3, 0, '5', 2.5]:
            with self.assertRaises(ValueError):
                swarm.create(self.directory, [{'brief':'invalid'}], max_parallel=invalid)
        self.plan(12, max_parallel=10)
        forge.swarm(self.tid, 'start')
        self.assertEqual(self.spawn.call_count, 10)
        self.assertEqual([n['status'] for n in self.graph()['nodes']].count('pending'), 2)

    def test_task_limit_includes_non_mesh(self):
        forge._save_task(dict(self.task, max_active_workers=9))
        self.unit(role='scout')
        self.plan(12)
        forge.swarm(self.tid, 'start')
        self.assertEqual(self.spawn.call_count, 8)
        self.assertEqual([n['status'] for n in self.graph()['nodes']].count('queued'), 4)
        self.assertFalse(forge.tick_queued(self.tid))

    def test_pressure_queue_cold_discovery_and_single_start(self):
        self.room.return_value = 0
        self.plan(2)
        forge.swarm(self.tid, 'start')
        ids = {n['agent_id'] for n in self.graph()['nodes']}
        self.assertEqual(len(ids), 2)
        for aid in ids:
            req = forge._read_json(self.directory/'agents'/aid/'request.json')
            self.assertEqual(req['status'], 'queued')
            self.assertNotIn('supervisor_pid', req)
            self.assertIn(cap.PRESSURE, req['queued_reason'])
        with mock.patch.object(forge, '_QUEUE_OBSERVER', {}), mock.patch.object(cap, '_rss', return_value=0):
            forge.tick_queued()
            self.assertEqual(self.spawn.call_count, 0)
            self.room.return_value = cap.START_BYTES
            forge.tick_queued()
            self.assertEqual(self.spawn.call_count, 1)
            self.room.return_value *= 2
            forge.tick_queued()
            forge.tick_queued()
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual({call.args[1].parent.name for call in self.spawn.call_args_list}, ids)

    def test_resource_block_is_not_a_terminal_answer(self):
        self.plan(2)
        plan = self.graph()
        a, b = plan['nodes']
        a.update(status='running', agent_id='agent-11111111')
        b.update(status='queued', agent_id='agent-22222222', queued_reason=cap.PRESSURE+'low')
        result = mesh.apply(plan, node_id='a0', agent_id=a['agent_id'], request_id='r',
                            action='wait', args=dict(mode='all', targets=['a1']))
        outcome, = result['outcomes']
        self.assertEqual((outcome['observation'], outcome['reason']), ('nonterminal', 'resource_blocked'))
        self.assertNotIn('result_sha256', outcome)
        self.room.return_value = 0
        self.assertFalse(forge._agent_capacity(self.tid, {'id': a['agent_id']}, new_process=False))

    def test_explicit_limit_rechecked_after_reservation(self):
        self.plan(2, max_parallel=1)
        original = forge.agent
        def interleave(*args, **kwargs):
            plan = self.graph()
            self.unit('agent-bbbbbbbb', role='scout')
            plan['nodes'][1].update(agent_id='agent-bbbbbbbb', status='running')
            swarm.save(self.directory, plan)
            return original(*args, **kwargs)
        with mock.patch.object(forge, 'agent', interleave):
            forge.swarm(self.tid, 'start')
        self.assertEqual(self.spawn.call_count, 0)
        self.assertEqual(self.graph()['nodes'][0]['status'], 'queued')
        self.assertIn('parallel slots', self.graph()['nodes'][0]['queued_reason'])
        self.assertFalse(forge.tick_queued(self.tid))

    def test_all_can_observe_pressure_on_both_targets_even_at_width_one(self):
        self.plan(3, max_parallel=1)
        forge.swarm(self.tid, 'start')
        plan = self.graph()
        actor = plan['nodes'][0]['agent_id']
        command = dict(node_id='a0', agent_id=actor, request_id='r')
        mesh.apply(plan, **command, action='wait', args=dict(mode='all', targets=['a1','a2']))
        swarm.save(self.directory, plan)
        self.room.return_value = 0
        for _ in range(2):
            forge.swarm(self.tid, 'tick')
        result = mesh.finish_wait(self.graph(), **command)
        self.assertEqual([o['reason'] for o in result['outcomes']], ['resource_blocked']*2)
        self.assertEqual(self.spawn.call_count, 1)

    def test_writer_gets_back_root_from_unstarted_child_under_pressure(self):
        parent = self.unit()
        child = self.unit('agent-bbbbbbbb', parent=parent.name, status='queued')
        self.room.return_value = 0
        real_tick = forge.tick_queued
        def once(tid):
            self.assertEqual(tick.call_count, 1)
            return real_tick(tid)
        with mock.patch.object(forge, 'tick_queued', side_effect=once) as tick:
            observation = json.loads(forge._wait_worker_child(self.tid, str(parent/'request.json'), child.name))
        self.assertEqual(observation['observation'], 'nonterminal')
        self.assertEqual(observation['status'], 'queued')
        self.assertFalse(forge._yielded_to(self.tid, parent.name, child.name))
        self.room.return_value = 10 * cap.START_BYTES
        self.assertFalse(real_tick(self.tid))
        self.assertEqual(self.spawn.call_count, 0)
        self.assertFalse((child/'result.json').exists())

    def test_wait_lends_only_selected_scout_the_slot_not_the_writer_lease(self):
        forge._save_task(dict(self.task, max_active_workers=1))
        parent = self.unit()
        pp = str(parent / 'request.json')
        first, selected, last = ['agent-' + char * 8 for char in 'bcd']
        for aid in (first, selected, last):
            queued = forge.agent(self.tid, 'spawn', agent_id=aid, role='scout', brief='read',
                                 _parent_request_path=pp)
            self.assertIn('Queued ' + aid, queued)
            self.assertIn('action="wait"', queued)
        self.assertFalse(forge.tick_queued(self.tid))

        def finish(script, path, log):
            self.assertEqual(path.parent.name, selected)
            self.assertIn('yielded', forge._admission_reason(self.tid, pp))
            self.assertIn('read-oriented', forge._admission_reason(self.tid, str(path), general=True))
            self.assertIn('exhausted', forge._agent_capacity(self.tid, dict(id=first, role='scout')))
            result = path.parent / 'result.json'
            forge._atomic_json(result, dict(status='done', result='evidence'))
            forge._atomic_json(path.parent / 'root-released.json', dict(
                unit_id=selected, result_sha256=forge._result_identity(result)))
            return 782

        self.spawn.side_effect = finish
        receipt = json.loads(forge.agent(self.tid, 'wait', agent_id=selected, _parent_request_path=pp))
        self.assertEqual(receipt['status'], 'settled')
        self.assertEqual(receipt['result']['result'], 'evidence')
        self.assertFalse(forge._admission_reason(self.tid, pp, general=True))
        self.assertFalse(forge.tick_queued(self.tid))
        forge._atomic_json(parent / 'result.json', dict(status='done'))
        forge.release_worker_root(pp)
        self.assertFalse(forge.tick_queued(self.tid))
        self.spawn.assert_called_once()
        for aid in (first, last):
            child = parent.parent / aid
            self.assertIn('terminal', forge._read_json(child / 'request.json')['queued_reason'])
            self.assertEqual(forge.control(self.tid, 'stop', aid)['status'], 'settled')
            self.assertTrue(forge._read_json(child / 'result.json')['never_started'])

    def test_read_only_wait_never_lends_a_writer_and_ignores_unrelated_jobs(self):
        self.patch('tick_queued', mock.Mock(side_effect=AssertionError('no launch expected')))
        parent = self.unit(role='reviewer')
        pp = str(parent / 'request.json')
        child = self.unit('agent-bbbbbbbb', role='scout', parent=parent.name, result=dict(status='done'))
        forge.release_worker_root(child/'request.json')
        editor = self.unit('agent-cccccccc', parent=parent.name, status='queued')
        grandchild = self.unit('agent-dddddddd', parent=child.name, role='reviewer', result=dict(status='done'))
        forge.release_worker_root(grandchild/'request.json')
        for forbidden in (editor, grandchild):
            receipt = json.loads(forge.agent(self.tid, 'wait', agent_id=forbidden.name, _parent_request_path=pp))
            self.assertEqual(receipt['status'], 'refused')
        self.assertFalse((parent/'handoff.json').exists())
        writer = self.unit('agent-eeeeeeee')
        forge._atomic_json(self.directory/'processes/proc-aaaaaaaa/request.json', dict(
            id='proc-aaaaaaaa', task_id=self.tid, parent_unit_id=writer.name, status='running'))
        self.assertTrue(forge._detached_writer_reason(self.tid))
        receipt = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name, _parent_request_path=pp))
        self.assertEqual(receipt['status'], 'settled')
        self.assertTrue(forge._detached_writer_reason(self.tid))

    def test_dead_reader_without_bound_checkpoint_cannot_lend_its_slot(self):
        parent = self.unit(role='reviewer')
        child = self.unit('agent-bbbbbbbb', role='scout', parent=parent.name, status='queued')
        forge._atomic_json(parent/'handoff.json', dict(state='waiting', child_unit_id=child.name))
        with mock.patch.object(forge, '_writer_ended', side_effect=lambda path: path == parent):
            self.assertFalse(forge.tick_queued(self.tid))
        self.assertIn('exited before handing off', forge._read_json(child/'request.json')['queued_reason'])
        self.spawn.assert_not_called()

    def test_read_wait_pause_fence_keeps_queued_child_unlaunched(self):
        forge._save_task(dict(self.task, max_active_workers=1))
        parent = self.unit(role='scout')
        child = self.unit('agent-bbbbbbbb', role='reviewer', parent=parent.name, status='queued')
        real_tick = forge.tick_queued
        def pause(tid):
            forge._atomic_json(self.directory / 'control.json', {'action': 'pause'})
            return real_tick(tid)
        with mock.patch.object(forge, 'tick_queued', side_effect=pause):
            receipt = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name,
                                             _parent_request_path=str(parent/'request.json')))
        self.assertIn('pause-fenced', receipt['reason'])
        self.assertEqual(forge._read_json(parent/'handoff.json')['state'], 'waiting')
        self.spawn.assert_not_called()

    def test_finish_cannot_lose_unpublished_reservation_and_cancel_can_close_it(self):
        self.plan(1)
        with mock.patch.object(forge, 'agent', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                forge.swarm(self.tid, 'start')
        aid = self.graph()['nodes'][0]['agent_id']
        with mock.patch.object(forge, '_finish_survey', side_effect=AssertionError('premature finish')):
            for status in ['starting', 'lost']:
                self.assertEqual(self.graph()['nodes'][0]['status'], status)
                self.assertIn('pending swarm', forge.finish(self.tid, submit=False))
                forge.swarm(self.tid, 'status')
        partial = self.directory/'agents'/aid
        partial.mkdir(parents=True)
        (partial/'request.json.abcdef.tmp').write_text('partial')
        forge.swarm(self.tid, 'cancel', plan=json.dumps(dict(request_id='cancel',target='a0')))
        self.assertFalse(mesh.pending_stops(self.graph()))
        self.assertEqual(self.graph()['nodes'][0]['mesh_cancel']['state'], 'confirmed')
        self.assertFalse(forge._units(self.tid,'agents'))
        self.assertEqual(self.spawn.call_count, 0)

    def test_interrupted_pid_publication_remains_active_until_tick(self):
        self.patch('_pid_alive', lambda pid, *_: bool(pid))
        self.plan(1)
        with mock.patch.object(forge, '_launch_agent_unlocked', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                forge.swarm(self.tid, 'start')
        aid = self.graph()['nodes'][0]['agent_id']
        unit = self.directory/'agents'/aid
        self.assertTrue((unit/'request.json').is_file())
        self.assertEqual(forge._unit_state(unit)['status'], 'starting')
        with mock.patch.object(forge.forge_intelligence, 'changed_files', return_value=[]), \
             mock.patch.object(forge, '_finish_unlocked', side_effect=AssertionError('premature finish')):
            self.assertIn('agents', forge.finish(self.tid, submit=False))
        forge.tick_queued(self.tid)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.spawn.call_args.args[1].parent.name, aid)

    def test_pause_between_mkdir_and_atomic_request_publication(self):
        self.patch('_pid_alive', lambda pid, *_: bool(pid))
        self.plan(1)
        with mock.patch.object(forge, 'agent', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                forge.swarm(self.tid, 'start')
        aid = self.graph()['nodes'][0]['agent_id']
        unit = self.directory/'agents'/aid
        unit.mkdir(parents=True)
        (unit/'request.json.abcdef.tmp').write_text('partial')
        self.assertEqual(forge.control(self.tid,'pause')['status'], 'settled')
        self.assertFalse((unit/'stop.json').exists())
        forge.tick_queued()
        self.assertEqual(self.spawn.call_count, 0)
        self.assertEqual(forge.control(self.tid,'resume')['status'], 'resumed')
        forge.tick_queued()
        forge.tick_queued()
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.spawn.call_args.args[1].parent.name, aid)

    def test_selected_stop_fences_unpublished_node_and_pause_cannot_claim_it(self):
        self.plan(2)
        with mock.patch.object(forge, 'agent', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                forge.swarm(self.tid, 'start')
        for i, node in enumerate(self.graph()['nodes']):
            aid = node['agent_id']
            if i:
                unit = self.directory/'agents'/aid
                unit.mkdir(parents=True)
                (unit/'request.json.abcdef.tmp').write_text('partial')
            self.assertEqual(forge.control(self.tid, 'pause', aid)['status'], 'refused')
            forge.agent(self.tid, 'stop', agent_id=aid)
            self.assertEqual(self.graph()['nodes'][i]['mesh_cancel']['state'], 'confirmed')
        forge.tick_queued()
        forge.swarm(self.tid, 'tick')
        self.assertEqual(self.spawn.call_count, 0)

    def test_rework_rearms_idle_pump(self):
        self.plan(1)
        forge.swarm(self.tid, 'start')
        unit = self.directory/'agents'/self.graph()['nodes'][0]['agent_id']
        forge._atomic_json(unit/'result.json', dict(status='done',result='first'))
        forge.release_worker_root(unit/'request.json')
        forge.forge_mesh_runtime.pump(forge, self.tid)
        self.assertFalse((self.directory/'mesh.pending').exists())
        forge.swarm(self.tid, 'rework', node_id='a0', message='correct this',
                    result_sha256=forge._result_identity(unit/'result.json'))
        with mock.patch.object(forge, '_QUEUE_OBSERVER', {}):
            forge.tick_queued()
            forge.tick_queued()
        self.assertEqual(self.spawn.call_count, 2)
        self.assertNotEqual(unit.name, self.graph()['nodes'][0]['agent_id'])

    def test_pause_between_reservation_and_publication(self):
        self.plan(1)
        seen = []
        original = forge.agent
        def pause(*args, **kwargs):
            seen.append(kwargs['agent_id'])
            forge.control(self.tid, 'pause')
            return original(*args, **kwargs)
        with mock.patch.object(forge, 'agent', pause):
            forge.swarm(self.tid, 'start')
        self.assertEqual(self.spawn.call_count, 0)
        self.assertEqual(self.graph()['nodes'][0]['status'], 'pending')
        self.assertEqual(forge.control(self.tid, 'resume')['status'], 'resumed')
        with mock.patch.object(forge, '_QUEUE_OBSERVER', {}):
            forge.tick_queued()
            forge.tick_queued()
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(seen, [self.graph()['nodes'][0]['agent_id']])

    def test_group_pause_does_not_cancel_unadmitted_branch(self):
        self.plan(1)
        forge.swarm(self.tid, 'start')
        plan = self.graph()
        aid = plan['nodes'][0]['agent_id']
        mesh.apply(plan, node_id='a0', agent_id=aid, request_id='r', action='spawn',
                   args=dict(id='child', role='scout', brief='read', deps=['a0']))
        swarm.save(self.directory, plan)
        unit = self.directory/'agents'/aid
        forge._atomic_json(unit/'result.json', dict(status='done', result='first'))
        forge.release_worker_root(unit/'request.json')
        with mock.patch.object(forge, '_writer_ended', return_value=True), \
             mock.patch.object(forge, '_pid_alive', return_value=False):
            forge.control(self.tid,'pause')
        self.assertNotIn('mesh_cancel', self.graph()['nodes'][1])
        self.assertEqual(forge.control(self.tid,'resume')['status'], 'resumed')
        forge.agent(self.tid, 'disposition', agent_id=aid, disposition='integrated',
                    result_sha256=forge._result_identity(unit/'result.json'))
        forge.swarm(self.tid,'tick')
        self.assertEqual(self.spawn.call_count, 2)

    def test_cancel_after_published_resume_before_plan_save(self):
        self.room.return_value = 0
        self.plan(1)
        forge.swarm(self.tid, 'start')
        aid = self.graph()['nodes'][0]['agent_id']
        forge.agent(self.tid, 'stop', agent_id=aid)
        plan = self.graph()
        new = forge.control(self.tid, 'resume', aid)['agent_id']
        swarm.save(self.directory, plan)  # simulate crash before saving the transfer
        forge.swarm(self.tid,'cancel',plan=json.dumps(dict(request_id='cancel',target='a0')))
        node, = self.graph()['nodes']
        self.assertEqual(node['agent_id'], new)
        self.assertEqual(node['mesh_cancel']['state'], 'confirmed')
        self.assertTrue(forge._read_json(self.directory/'agents'/new/'result.json')['never_started'])
        self.assertEqual(self.spawn.call_count, 0)
