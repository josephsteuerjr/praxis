"""Linked worker starts: real queue, event and cold receipt; no process or model."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import forge
import forge_runtime
import work_receipts as receipts
from core import events, notices
from test_work_receipts_1612 import ROOT, WORKER, change, save


class LinkedLaunch(unittest.TestCase):
    def setUp(self):
        self.enterContext(forge.frame_language.use('en'))
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tasks = self.base / 'memory/.forge/tasks'
        self.unit = tasks / ROOT / 'agents' / WORKER
        save(tasks / ROOT / 'task.json', dict(id=ROOT, status='active', root=str(self.base), linked_work=True))
        for obj, name, value in ((forge, 'BASE', self.base), (forge, 'STATE_DIR', tasks.parent), (forge, 'TASKS_DIR', tasks),
                                 (forge, '_QUEUE_OBSERVER', {}), (forge, '_RECON_STATE', {'ts': 0}),
                                 (events, 'JOURNAL', self.base / 'events.jsonl'),
                                 (events, 'DELIVERED', self.base / 'delivered.json')):
            self.enterContext(patch.object(obj, name, value))
        self.enterContext(patch.object(notices, 'note_node'))
        self.enterContext(patch.object(forge, '_wake_load_seen', return_value=set()))
        self.spawn = self.enterContext(patch.object(forge, '_spawn_runner', side_effect=OSError('no runner')))
        self.capacity = self.enterContext(patch.object(forge, '_agent_capacity', return_value=''))

    def launch(self, *, queued):
        self.capacity.return_value = 'busy' if queued else ''
        message = forge.agent(ROOT, 'spawn', agent_id=WORKER, role='scout', brief='fixture')
        if queued:
            self.assertIn('Queued', message)
            self.spawn.assert_not_called()
            self.capacity.return_value = ''
            target = receipts.lookup(self.base, ROOT, WORKER)
            outcome, = forge.tick_queued(ROOT)
            self.assertEqual('not_started', outcome['status'])
            self.assertTrue(receipts.matches_target(target, receipts.recover(self.base, ROOT, WORKER)))
        else:
            self.assertIn('did not start', message)
        self.spawn.assert_called_once()

    def check_receipt(self, *, quiet):
        event, = events.forge_publications(set())
        self.assertIs(event['payload']['reported_inline'], quiet)
        self.assertTrue(event['payload']['linked_work'])
        fact = receipts.resolve(self.base, event)
        self.assertTrue(fact['terminal'], fact)
        self.assertEqual(fact['execution'], 'failed')
        self.assertFalse(fact['can_prove_criterion'])
        self.assertIs(fact['quiet'], quiet)
        self.assertEqual(fact['key'], receipts.recover(self.base, ROOT, WORKER)['key'])
        self.assertFalse((self.unit / 'checkpoint.json').exists())
        self.assertIn('root-released.json', {Path(ref).name for ref in fact['refs']})
        fact, matches = receipts.prepare_poll(self.base, ROOT, WORKER, 'coding_agent')
        self.assertTrue(matches(forge.agent(ROOT, 'poll', agent_id=WORKER)), fact)
        return event

    def test_only_direct_spawn_is_quiet(self):
        self.launch(queued=False)
        self.check_receipt(quiet=True)

    def test_queue_failure_recovers_without_event_and_republishes_once(self):
        with patch.object(events, 'emit', return_value=None):
            self.launch(queued=True)
        cold = receipts.recover(self.base, ROOT, WORKER)
        self.assertTrue(cold['terminal'], cold)
        self.assertFalse(cold['quiet'])
        self.assertEqual(1, forge.reconcile_subagent_events(force=True))
        self.assertEqual(0, forge.reconcile_subagent_events(force=True))
        self.check_receipt(quiet=False)

    def test_missing_or_changed_proof_and_pending_stop_do_not_finish_wait(self):
        self.launch(queued=True)
        event = self.check_receipt(quiet=False)
        for path, fields in [('root-released.json', {'failed_start_for': ''}),
                             ('root-released.json', {'unit_id': 'agent-00000000'}),
                             ('request.json', {'wait_launch_id': 'not-part-of-stable-assignment'}),
                             ('result.json', {'reported_inline': True}), ('stop.json', {'state': 'pending'})]:
            with self.subTest(path=path, fields=fields):
                file = self.unit / path
                original = file.read_bytes() if file.exists() else None
                try:
                    if original is None:
                        save(file, fields)
                    else:
                        change(file, **fields)
                    self.assertFalse(receipts.resolve(self.base, event)['terminal'])
                    self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])
                finally:
                    if original is None:
                        file.unlink()
                    else:
                        file.write_bytes(original)
        (self.unit / 'root-released.json').unlink()
        self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])

    def test_uncertain_launch_without_receipt_never_publishes_a_failure(self):
        self.spawn.side_effect = RuntimeError('no definite spawn outcome')
        reply = forge.agent(ROOT, 'spawn', agent_id=WORKER, role='scout', brief='fixture')
        self.assertIn('unconfirmed', reply)
        self.assertFalse(events.forge_publications(set()))
        self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])

    def cancelled(self, target):
        fact = receipts.recover(self.base, ROOT, WORKER)
        self.assertTrue(fact['terminal'] and fact['quiet'], fact)
        self.assertEqual(fact['execution'], 'cancelled')
        self.assertTrue(receipts.matches_target(target, fact))
        self.assertFalse(fact['can_prove_criterion'])
        self.assertNotIn('never_started', forge._read_json(self.unit/'result.json'))
        forge.reconcile_subagent_events(force=True)
        event, = events.forge_publications(set())
        self.assertEqual(receipts.resolve(self.base, event)['key'], fact['key'])

    def test_control_binds_a_published_process_before_recover(self):
        self.spawn.side_effect = None
        self.spawn.return_value = 4567
        identity = dict(pid=4567, birth='test-launch')
        with patch.object(forge, '_proc_started_at', return_value='test-launch'), \
             patch('forge_liveness.capture', return_value=identity), patch('forge_liveness.observe'):
            forge.agent(ROOT, 'spawn', agent_id=WORKER, role='worker', brief='fixture')
        self.assertEqual(forge._read_json(self.unit/'request.json')['process_identity'], identity)
        target = receipts.lookup(self.base, ROOT, WORKER)
        with patch.object(forge, '_kill_tree', return_value=forge.KillTreeReply('fixture', status='stopped')), \
             patch.object(forge, '_pid_alive', return_value=False):
            result = forge.control(ROOT, 'stop', WORKER)
        self.assertEqual(result['status'], 'settled', result)
        self.cancelled(target)
        change(self.unit/'stop.json', process_identity=dict(identity, birth='another-launch'))
        self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])
        change(self.unit/'stop.json', process_identity=identity)
        change(self.unit/'request.json', supervisor_pid=4568)
        self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])

    def test_control_before_replacement_publication_is_not_generic_pidless_stop(self):
        child = 'agent-12345678'
        args = dict(action='wait', agent_id=child)
        request = dict(task_id=ROOT, id=WORKER, root=str(self.base), created='T0', role='scout',
                       status='starting', queued_reason='', supervisor_publication_required=True,
                       wait_launch_id='a'*32)
        save(self.unit/'request.json', request)
        journal = forge_runtime.Journal(self.unit)
        try:
            journal.start(request, dict(next_boundary='tool_in_flight', iteration=1, trace=[],
                pending=dict(calls=[dict(id='c', name='delegate', input=args)], next_call=0, results=[])))
            journal.event('tool_start', call_id='c', tool='delegate',
                          input_ref=journal.payload(json.dumps(args, sort_keys=True)))
            journal.event('tool_dispatch', call_id='c', tool='delegate')
        finally:
            journal.close()
        _, wait = forge_runtime.wait_checkpoint(self.unit, request, child)
        save(self.unit/'handoff.json', dict(state='returned', child_unit_id=child, wait=wait,
             restart_requested=True, wait_launch_id=request['wait_launch_id']))
        target = receipts.lookup(self.base, ROOT, WORKER)
        result = forge.control(ROOT, 'stop', WORKER)
        self.assertEqual(result['status'], 'settled', result)
        self.cancelled(target)
        for file, fields in [('stop.json', dict(unpublished_wait_sha256=None)),
                             ('request.json', dict(wait_launch_id='b'*32)),
                             ('handoff.json', dict(state='waiting')),
                             ('checkpoint.json', dict(generation='b'*32))]:
            with self.subTest(file=file):
                path = self.unit/file
                raw = path.read_bytes()
                try:
                    change(path, **fields)
                    self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])
                finally:
                    path.write_bytes(raw)
        save(self.unit/'windows-job.json', {})
        self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])
