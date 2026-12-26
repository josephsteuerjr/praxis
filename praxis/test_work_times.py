"""One card, two independently observed conditions, no inferred DM events."""
from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_work_dispatch as fixture
import work_cases
import work_dispatch as dispatch
import work_store


class TimedInput(unittest.TestCase):
    def setUp(self):
        self.fx = fx = fixture.Dispatch()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.enterContext(patch('workshop.BASE', fx.base))
        self.now = 100
        self.enterContext(patch.object(dispatch, 'time', SimpleNamespace(time=lambda: self.now)))
        self.when = datetime.fromtimestamp(200, timezone.utc).isoformat()
        self.path = fx.base / 'workspace/inbox/private/bill'
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'123')
        self.doc = dict(path='workspace/inbox/private/bill', size=3, sha256=hashlib.sha256(b'123').hexdigest())

    def data(self, rule):
        return self.fx.accept(wait_for='document', reply_to=7, time_rule=rule, when=self.when, slot=rule)

    def observed(self):
        return [json.loads(frame.split('\n')[-1]) for _, frame in self.fx.calls]

    def test_document_first_and_duplicate(self):
        either, both = self.data('either'), self.data('both')
        for _ in range(2):
            dispatch.observe(42, 8, sender_id=42, reply_to=7, document=self.doc)
            self.fx.tick()
        first, = self.observed()
        self.assertEqual((first['work_id'], first['timed_return']),
                         (either, dict(as_of=100, received=True, elapsed=False)))
        self.now = 200
        self.fx.tick()
        self.fx.tick()
        _, second = self.observed()
        self.assertEqual((second['work_id'], second['event']['message_id']), (both, 8))
        self.assertTrue(second['timed_return']['elapsed'])

    def test_deadline_first_and_late_input(self):
        either, both = self.data('either'), self.data('both')
        dispatch.observe(42, 8, sender_id=42, reply_to=6, document=self.doc)
        dispatch.observe(42, 9, sender_id=42, reply_to=7, text='bill')
        self.now = 201
        self.fx.tick()
        self.fx.tick()
        first, = self.observed()
        self.assertEqual((first['work_id'], first['event']), (either, {}))
        self.assertEqual(first['timed_return'], dict(as_of=201, received=False, elapsed=True))
        dispatch.observe(42, 10, sender_id=42, reply_to=7, document=self.doc)
        self.fx.tick()
        _, second = self.observed()
        self.assertEqual((second['work_id'], second['event']['message_id']), (both, 10))

    def test_reservation_cuts_off_late_input_until_explicit_rearm(self):
        wid = self.data('either')
        self.now = 202
        async def lost(goal, **kw):
            self.assertTrue(await kw['on_open']())
            return False
        self.fx.runner._task_window = lost
        self.fx.tick()
        self.fx.runner._task_window = self.fx.window
        dispatch.observe(42, 8, sender_id=42, reply_to=7, document=self.doc)
        self.now = 210
        self.fx.tick()
        replay, = self.observed()
        self.assertEqual((replay['timed_return']['as_of'], replay['event']), (202, {}))
        row = work_cases.execute(self.fx.source, 'defer', work_id=wid, revision=work_store.card(wid)['revision'], wait_for='message')
        for key in ('timed_return', 'time_rule'):
            self.assertNotIn(key, row['continuity'])
        self.fx.tick()
        self.assertEqual(len(self.fx.calls), 1)
        dispatch.observe(42, 11, sender_id=42, text='new')
        self.fx.tick()
        self.assertEqual(self.observed()[1]['event']['message_id'], 11)

    def test_changed_document_at_handoff_never_reaches_model(self):
        wid = self.data('either')
        dispatch.observe(42, 8, sender_id=42, reply_to=7, document=self.doc)
        async def replace(goal, **kw):
            original = kw['on_run']
            def on_run(rid):
                self.path.write_bytes(b'321')
                original(rid)
            await self.fx.window(goal, **dict(kw, on_run=on_run))
        self.fx.runner._task_window = replace
        with self.assertRaisesRegex(ValueError, 'document changed'):
            self.fx.tick()
        self.fx.tick()
        self.assertFalse(self.fx.calls)
        self.assertEqual(work_store.card(wid)['status'], 'blocked')

    def test_never_infer_either_or_both(self):
        for args in (dict(wait_for='message', when=self.when), dict(wait_for='document', time_rule='either'),
                     dict(wait_for='time', time_rule='both', when=self.when),
                     dict(wait_for='message', time_rule='both', when='2030-10-10'),
                     dict(wait_for='message', time_rule='maybe', when=self.when)):
            with self.assertRaises(ValueError):
                self.fx.accept(**args)
        self.assertEqual(work_store.task_ids(), [])

    def test_wrong_sender_cannot_enter_on_deadline(self):
        wid = self.data('either')
        event = dict(sender_id='41', chat_id='42', message_id=9, reply_to=7, document=self.doc)
        work_cases.update(wid, lambda row: row['continuity'].update(event=event))
        self.now = 300
        self.fx.tick()
        self.assertFalse(self.fx.calls)

    def test_must_select_new_wait_after_deadline_and_preserve_external_hold(self):
        from run_context import RunContext
        wid = self.data('either')
        self.now = 300
        self.fx.status = 'paused'
        self.fx.tick()
        rid = self.fx.calls[0][0]
        ctx = RunContext.from_dict(self.fx.manager.manifest(rid)['context'])
        args = dict(work_id=wid, revision=work_store.card(wid)['revision'], next_move='Correction')
        with self.assertRaisesRegex(ValueError, 'new wait_for'):
            work_cases.execute(ctx, 'revise', **args)
        row = work_cases.execute(self.fx.source, 'revise', **args, wait_for='ready')
        self.assertEqual(row['status'], 'blocked')
        self.assertIn(rid, row['blocker'])
        self.fx.tick()
        self.assertEqual(len(self.fx.calls), 1)
