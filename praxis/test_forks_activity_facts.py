"""Synthetic RunManager receipts only; no agent, transport or live data."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import forks_activity_facts as facts
import forks_runs as runs
from run_context import RunContext
from run_manager import RunManager
from telegram_outbox import stable_random_id


@unittest.skipUnless(os.name == 'posix', 'uses POSIX no-follow evidence reads')
class TestActivityFacts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.manager = RunManager(self.base)
        ctx = RunContext.create(run_id='r', kind='chat_turn', goal='private goal', principal_id='42',
                                scope='owner', origin_chat_id='42', delivery_chat_id='42',
                                origin_message_ids=[7, -1, 0, 7, 9])
        self.ctx = self.manager.create(ctx, 'private context')
        self.path = self.manager.path('r')
        self.manager.transition('r', 'running')

    def load(self):
        return facts.load(self.base, '42', 'r')[1]

    def test_exact_steps_not_bodies(self):
        m = self.manager
        secret = 'sk-' + 'x' * 32
        m.append_event('r', 'model_started', call_id='m')
        m.append_event('r', 'model_completed', call_id='m', model='a-1.0', duration_ms=70,
                       usage={'in': 55, 'out': 0, 'cache_read': True, 'private': 3}, stop_reason='private')
        m.append_event('r', 'model_failed', call_id=secret, model='/private/path', error='private', duration_ms=8)
        start = m.start_tool('r', 'c', 'inspect', {'path': 'private'}, side_effect=False)
        ref = m.store_result('r', 'private result', call_id='c', name='inspect',
                             metadata=dict(outcome='partial', operations=['private']))
        m.transition('r', 'failed', details={'message_ids': ['123']})
        m.write_recap('r', 'private recap', promote=False)
        with patch.object(runs, 'read_evidence_bytes', wraps=runs.read_evidence_bytes) as reads:
            data = self.load()
        self.assertEqual({c.args[0].name for c in reads.call_args_list}, {'manifest.json'})
        self.assertEqual(data['version'], runs._snapshot(self.base, 'r', '42').digest.hexdigest())
        self.assertEqual((data['kind'], data['created_at'], data['status']), ('chat_turn', self.ctx.created_at, 'failed'))
        self.assertEqual((data['origins'], data['sent']), ([7, 9], []))
        for forbidden in ('private', secret, 'RECAP.md', 'results/'):
            self.assertNotIn(forbidden, json.dumps(data))
        steps = data['steps']
        self.assertEqual([s['kind'] for s in steps], ['model_started', 'model_completed', 'model_failed',
                                                      'tool_started', 'tool_result', 'recap_written'])
        self.assertEqual((steps[1]['model'], steps[1]['usage'], steps[1]['duration_ms']),
                         ('a-1.0', {'in': 55, 'out': 0}, 70))
        self.assertEqual((steps[4]['tool'], steps[4]['outcome'], steps[4]['start_seq'], steps[4]['result_id']),
                         ('inspect', 'partial', start['seq'], ref['result_id']))
        with self.assertRaises(ValueError):
            facts.load(self.base, '43', 'r')
        m.append_event('r', 'tool_model_response', projection='desk')
        with self.assertRaises(ValueError):
            self.load()

    def reply(self, call='c', peer=42, mid=71, late=False):
        m = self.manager
        key = 'telegram-outbox:r:tool:' + call
        text = 'private' * 500
        m.start_tool('r', call, 'reply', {'text': text}, side_effect=True, idempotency_key=key)
        entry = dict(run_id='r', call_id=call, key=key, kind='text', tool='reply', purpose='tool:reply',
                     peer_id=peer, topic_id=None, reply_to=None, random_id=stable_random_id(key),
                     payload=dict(text=text, sha256=hashlib.sha256(text.encode()).hexdigest()))
        origin = {k: self.ctx.to_dict()[k] for k in ('principal_id', 'scope', 'origin_chat_id',
                                                    'origin_message_ids', 'delivery_chat_id')}
        intent = dict(schema='praxis.direct-outbox-intent.v1', entry=entry, origin=origin, projection={})
        accepted = dict(schema='praxis.direct-outbox-projection.v1', key=key, message_id=mid, projection='ok')
        m.store_result('r', json.dumps(intent), name='telegram-outbox-intent', call_id=call,
                       event_kind='direct_outbox_intent')
        if late:
            m.store_result('r', 'uncertain', name='reply', call_id=call, metadata={'outcome': 'in_doubt'})
            m.transition('r', 'done')
            self.assertEqual(self.load()['sent'], [])
        ref = m.store_result('r', json.dumps(accepted), name='telegram-outbox-projection', call_id=call,
                             event_kind='direct_outbox_projection')
        if not late:
            m.store_result('r', 'private', name='reply', call_id=call)
        return self.path / ref['path']

    def test_late_acceptance_does_not_rewrite_the_tool_outcome(self):
        self.reply(late=True)
        data = self.load()
        self.assertEqual(data['sent'], [71])
        self.assertEqual(data['steps'][-1]['outcome'], 'in_doubt')
        self.assertGreater(data['receipt_seq'][71], data['steps'][-1]['seq'])

    def test_ambiguous_receipt_is_not_an_ordering_witness(self):
        self.reply()
        self.reply('second')
        self.manager.transition('r', 'done')
        self.assertEqual(self.load()['sent'], [])

    def test_sent_needs_exact_evidence(self):
        receipt = self.reply()
        self.reply('other', peer=43, mid=72)
        self.reply('bad', mid=True)
        m = self.manager
        m.start_tool('r', 'delivery:r', 'telegram.deliver', dict(chat_id='42', text_chars=7, media_count=0),
                     side_effect=True, idempotency_key='telegram-delivery:r')
        m.store_result('r', json.dumps(dict(text='private', message_ids=['73'], silent=False, media_count=0)),
                       name='telegram-delivery', call_id='delivery:r')
        m.transition('r', 'done')
        data = self.load()
        self.assertEqual(data['sent'], [71, 73])
        self.assertNotIn('private', json.dumps(data))
        receipt.write_bytes(receipt.read_bytes().replace(b'71', b'91'))
        self.assertEqual(self.load()['sent'], [73])  # Neither the preview nor the swapped proof.

    def test_publication_during_read_rejected(self):
        self.manager.transition('r', 'done')
        original = runs._snapshot

        def changed(*args, **kwargs):
            snapshot = original(*args, **kwargs)
            with (self.path / 'events.jsonl').open('ab') as wal:
                wal.write(b'{')
            return snapshot

        with patch.object(runs, '_snapshot', changed), self.assertRaises(ValueError):
            self.load()
