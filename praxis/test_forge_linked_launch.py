"""Linked worker starts: real queue, event and cold receipt; no process or model."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import forge
import work_receipts as receipts
from core import events, notices
from test_work_receipts_1612 import ROOT, WORKER, change, save


class LinkedLaunch(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        tasks = self.base / 'memory/.forge/tasks'
        self.unit = tasks / ROOT / 'agents' / WORKER
        save(tasks / ROOT / 'task.json', dict(id=ROOT, status='active', root=str(self.base), linked_work=True))
        for obj, name, value in ((forge, 'BASE', self.base), (forge, 'TASKS_DIR', tasks),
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
            self.assertIn('не стартовал', message)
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
        self.assertIn('не подтверждён', reply)
        self.assertFalse(events.forge_publications(set()))
        self.assertFalse(receipts.recover(self.base, ROOT, WORKER)['terminal'])
