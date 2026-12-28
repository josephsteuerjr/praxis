"""The projected group loop and the runner's real addressed FIFO share a dispatch cut."""
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch

import forks_freshness
import run_resume
import test_forks_freshness as fresh
from test_forks_frame import agent, fe, flow, ml, runner, ROOM, OLD, NEW


@unittest.skipUnless(sys.platform == 'linux', 'POSIX Store lease')
class ActiveRefresh(unittest.TestCase):
    def setUp(self):
        self.case = fresh.Fresh()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.manager = self.case.manager
        self.flow = self.case.flow
        self.wake = self.case.case._wake(3, OLD)
        self.inbox = runner._ActiveAddressedInbox(ROOM, self.wake)
        self.enterContext(patch.multiple(runner, _active_addressed_inboxes={ROOM: self.inbox},
                                       _group_wakes={ROOM: self.wake}, _group_wakes_waiting={}))
        self.enterContext(patch.object(runner.addressed_replies, 'covered', return_value=False))

    def turn(self):
        tape = self.wake.epoch_snapshot
        history, current = runner._group_dialogue(self.wake.turns_snapshot, exact=True)
        ctx = agent.ChannelContext(chat_id=ROOM, room_id=ROOM, principal_id=2, is_dm=False,
                                   known=True, addressed=True, address_kind='reply',
                                   origin_message_id=3, origin_text=OLD, address_message_id=3,
                                   telegram_root_group=True)
        token = agent._TURN_ADDRESSED_INBOUND.set(self.inbox)
        try:
            with fe.bind(ROOM, tape['anchor'], tape=tape):
                result = agent.voice_turn_envelope(ROOM, self.wake.context_snapshot, 'Lee', ctx=ctx,
                                                   history=history, current_text=current)
        finally:
            agent._TURN_ADDRESSED_INBOUND.reset(token)
        self.addCleanup(flow.work_loop.release, result.run_id)
        return result

    def arrival(self, mid, text):
        self.flow._msg(mid, text)
        wake = self.case.case._wake(mid, text)
        self.assertTrue(runner._install_group_wake(ROOM, wake))
        return wake

    def test_refresh_preserves_frozen_membership_and_offers_only_one_late_address(self):
        def arrive(text):
            self.arrival(7, 'FIFO-FIRST')
            self.arrival(4, 'FIFO-SECOND')
            # Life can already have committed before routing puts the address in a FIFO.
            self.flow._msg(5, 'NOT-YET-IN-FIFO')
            self.flow._edit(3, NEW)
            return self.case.effect(text)

        with patch.dict(agent.TOOL_IMPL, {'reply': arrive}):
            result = self.turn()
        self.assertFalse(result.failed or result.deferred)
        first, second = map(str, self.case.requests)
        self.assertIn(OLD, first)
        self.assertIn(NEW, second)
        self.assertNotIn(OLD, second)
        self.assertIn('unrelated-neighbour', second)
        self.assertEqual(second.count('FIFO-FIRST'), 1)
        self.assertNotIn('FIFO-SECOND', second)
        self.assertNotIn('NOT-YET-IN-FIFO', second)
        self.assertEqual(self.inbox.read_ids(), [3, 7])
        self.assertEqual(self.inbox.pending_ids(), {4})

    def test_final_admission_rejection_does_not_ack_opening(self):
        check = forks_freshness.admit

        def raced():
            self.case.path.write_bytes(b'ChangedJustBeforeDispatch')
            check()

        with patch.object(forks_freshness, 'admit', raced):
            result = self.turn()
        self.assertTrue(result.failed)
        self.assertFalse(self.case.requests)
        self.assertFalse(self.inbox.read_ids())
        self.assertIsNone(self.inbox.observed)
        self.assertTrue(self.inbox.profile_retry)

    def test_second_refresh_keeps_already_offered_address_not_new_arrivals(self):
        def action(text):
            if not self.case.effects:
                self.arrival(7, 'FIFO-ALREADY-OFFERED')
                self.arrival(4, 'FIFO-NEXT')
            else:
                self.flow._msg(5, 'NOT-ADMITTED')
                self.flow._edit(3, NEW)
            return self.case.effect(text)

        def provider(role, **kwargs):
            response = self.case.provider(role, **kwargs)
            if len(self.case.requests) == 2:
                return fresh.call('reply', 'second', text='second')
            return response

        with patch.dict(agent.TOOL_IMPL, {'reply': action}), patch.object(agent.llm, 'chat', provider):
            result = self.turn()
        self.assertFalse(result.failed or result.deferred)
        _, second, third = map(str, self.case.requests)
        self.assertIn('FIFO-ALREADY-OFFERED', second)
        self.assertNotIn('FIFO-NEXT', second)
        self.assertEqual(third.count('FIFO-ALREADY-OFFERED'), 1)
        self.assertEqual(third.count('FIFO-NEXT'), 1)
        self.assertIn(NEW, third)
        self.assertNotIn('NOT-ADMITTED', third)
        self.assertEqual(self.inbox.read_ids(), [3, 4, 7])

    def test_reopened_anchor_is_not_also_in_the_reselected_tape(self):
        def edit(text):
            self.flow._edit(3, NEW)
            self.inbox.revise(3, query=NEW, source_id='3:edit:1')
            return self.case.effect(text)

        with patch.dict(agent.TOOL_IMPL, {'reply': edit}):
            result = self.turn()
        self.assertFalse(result.failed or result.deferred)
        second = str(self.case.requests[1])
        self.assertNotIn(OLD, second)
        self.assertEqual(second.count(NEW), 1)
        self.assertEqual(self.inbox.read_ids(), [3])

    def test_life_edit_before_fifo_revision_cannot_resurrect_superseded_query(self):
        def race(text):
            wake = self.arrival(4, 'SUPERSEDED-LATE')
            self.flow._edit(4, 'CURRENT-LATE')
            # Duplicate admission can change the runner's known revision but
            # cannot retroactively change a frozen wake already in the FIFO.
            self.inbox.put(replace(wake, revision_source_id='4:edit:1', inbound_text='CURRENT-LATE'))
            return self.case.effect(text)

        with patch.dict(agent.TOOL_IMPL, {'reply': race}):
            result = self.turn()
        self.assertTrue(result.deferred)
        self.assertEqual(len(self.case.requests), 1)
        self.assertEqual(self.inbox.read_ids(), [3])
        self.assertEqual(self.inbox.pending_ids(), {4})

    def interrupted(self, effect):
        save = self.manager.store_result

        def race(*args, **kwargs):
            ref = save(*args, **kwargs)
            if kwargs.get('event_kind') == 'model_input' and self.case.requests:
                self.case.path.write_bytes(b'ChangedDuringSecondInput')
            return ref

        with patch.object(self.manager, 'store_result', race), patch.dict(agent.TOOL_IMPL, {'reply': effect}):
            result = self.turn()
        self.assertTrue(result.deferred)
        self.assertEqual(self.manager.manifest(result.run_id)['status'], 'paused')
        self.assertEqual(len(self.case.requests), 1)
        return result.run_id

    def test_interrupted_provider_preserves_staged_media_and_can_resume(self):
        spool = agent.media.MediaSpool(ml.BASE / 'spool')
        self.enterContext(patch.object(agent, '_media_spool', return_value=spool))
        staged = []

        def stage(text):
            item = spool.resolve_outbound_bytes(b'test document', kind='document', filename='doc.txt',
                                                 target_chat_id=ROOM, reply_to_message_id=3, scope='group')
            item = replace(item, run_id=self.case.rid)
            agent._TURN_OUTBOUND.get().append(item)
            staged.append(item)
            return self.case.effect(text)

        rid = self.interrupted(stage)
        self.assertEqual(staged[0].path.read_bytes(), b'test document')
        plan = run_resume.plan_resume(self.manager, rid, outbound_roots=[spool.root])
        self.assertEqual(plan.kind, 'continue_checkpoint', plan.reason)
        self.assertEqual([ref.queue_id for ref in plan.outbound], [staged[0].queue_id])
        self.assertFalse(spool.pending())
        self.case.resume('continue_checkpoint')
        self.assertEqual([item.queue_id for item in spool.pending()], [staged[0].queue_id])
        self.assertEqual(len(staged), 1)

    def test_rejected_late_item_stays_with_successor_not_the_resumed_checkpoint(self):
        import tool_profile
        tool_profile.initialize(ml.BASE, deploy_sha='1'*40, catalog=[{'name': 'reply'}])
        self.enterContext(patch.object(tool_profile, 'load', return_value=tool_profile.load(ml.BASE)))
        late = []

        def arrive(text):
            late.append(self.arrival(4, 'WITHHELD-LATE'))
            return self.case.effect(text)

        rid = self.interrupted(arrive)
        self.assertEqual(self.inbox.read_ids(), [3])
        self.assertEqual(self.inbox.observed, 3)
        key = runner._group_wake_key(ROOM, late[0])
        self.assertTrue(key)
        self.assertNotIn(key, dict(agent._model_wake_evidence(self.manager, rid)))
        plan = run_resume.plan_resume(self.manager, rid)
        self.assertEqual(plan.kind, 'continue_checkpoint', plan.reason)
        self.assertNotIn('WITHHELD-LATE', str(plan.checkpoint['messages']))
        runner._active_addressed_inboxes.clear()
        runner._release_answered_wake(ROOM, self.wake, opening_ids=self.inbox.read_ids(),
                                      preserve_ids=self.inbox.pending_ids())
        self.assertEqual(runner._group_wakes[ROOM].message_id, 4)
        self.case.resume('continue_checkpoint')
        self.assertNotIn('WITHHELD-LATE', str(self.case.requests[1]))
        self.assertEqual(agent.resumed_wakes([key]), (set(), set()))
