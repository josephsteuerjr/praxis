"""Synthetic real consumer: durable group request, hand receipts, crash, resume."""
import copy
import json
import os
import sys
import unittest
from unittest.mock import patch

import forks_freshness
import run_resume
import test_forks_frame as live
from test_coverage_vs_current import OTHER, ROOM

agent, ml = live.agent, live.ml
OLD, NEW = live.OLD, live.NEW


class Crash(BaseException):
    pass


def call(name, cid, **args):
    return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[
        dict(type='tool_use', name=name, id=cid, input=args)])


@unittest.skipUnless(sys.platform == 'linux', 'POSIX Store lease')
class Fresh(unittest.TestCase):
    def setUp(self):
        self.case = live.StoreWakeTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.flow = self.case.flow
        self.store = self.case.store
        self.manager = agent._runs()
        self.path = ml.MEM_DIR / 'rooms' / f'{ROOM}.md'
        self.path.parent.mkdir(exist_ok=True, parents=True)
        self.path.write_bytes(b'ProfileBefore1138')
        self.requests = []
        self.rid = None
        self.effects = []
        self.enterContext(patch.object(agent.social, 'category', return_value='known'))
        self.enterContext(patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off'))
        self.enterContext(patch.object(agent.llm, 'chat', self.provider))
        self.enterContext(patch.dict(agent.TOOL_IMPL, {'reply': self.effect}))

    def provider(self, role, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        self.rid = agent.run_context.current_run().run_id
        if len(self.requests) == 1:
            return call('reply', 'first', text='quotation ' + getattr(self, 'quotation', OLD))
        return call('end_turn', 'close', outcome='done')

    def effect(self, text):
        self.effects.append(text)
        return 'tool echoed ' + OLD

    def turn(self):
        return self.flow.turn(3, OLD)

    def pause(self, *, checkpoint=True, unstarted=False):
        existing = self.manager.store_result

        def interrupt(*args, **kw):
            result = existing(*args, **kw)
            kind = kw.get('event_kind', 'tool_result')
            if unstarted and kind == 'model_output':
                raise Crash
            if not unstarted and ((checkpoint and kind == 'run_checkpoint' and kw['call_id'] != 'checkpoint-initial')
                                  or (not checkpoint and kind == 'tool_result' and kw['call_id'] == 'first')):
                raise Crash
            return result

        with patch.object(self.manager, 'store_result', interrupt), self.assertRaises(Crash):
            self.turn()
        self.addCleanup(live.flow.work_loop.release, self.rid)
        self.manager.recover(run_ids=[self.rid])
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'paused')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.effects), 0 if unstarted else 1)

    def resume(self, kind):
        report = agent.resume_durable_run(self.rid)
        self.assertEqual(report['plan_kind'], kind, report)
        self.assertEqual(report['status'], 'completed', report)
        self.assertEqual(self.requests[0]['tools'], self.requests[1]['tools'])
        self.assertEqual(self.rid, report['run_id'])

    def verify(self):
        a, b = [json.dumps([req['system'], req['messages']], ensure_ascii=False) for req in self.requests]
        self.assertIn(OLD, a)
        self.assertNotIn(OLD, b)
        self.assertIn('unrelated-neighbour', b)
        self.assertIn('ResultRef', b)
        self.assertIn('result-', b)
        rows = list(self.manager.iter_events(self.rid))
        self.assertEqual([r['call_id'] for r in rows if r['kind'] == 'tool_result'],
                         ['first', 'close', 'delivery:' + self.rid])
        self.assertTrue(any(r['kind'] == 'forks_frame_refreshed' for r in rows))
        self.assertFalse(forks_freshness.evidence())
        saved = [run_resume.read_full_json_result(self.manager, self.rid, r['result'])
                 for r in rows if r['kind'] == 'model_input']
        self.assertEqual(saved[-1]['messages'], self.requests[-1]['messages'])
        self.assertNotEqual(saved[0]['forks_frame'], saved[-1]['forks_frame'])
        return b

    def test_live_replaces_all_copies_before_next_call(self):
        def edit(text):
            self.flow._edit(3, NEW)
            return self.effect(text)
        with patch.dict(agent.TOOL_IMPL, {'reply': edit}):
            self.turn()
        self.assertEqual(len(self.effects), 1)
        self.assertIn(NEW, self.verify())

    def test_resume_checkpoint_with_changed_profile_and_edit(self):
        self.pause()
        stamp = self.path.stat()
        self.path.write_bytes(b'ProfileUpdate1138')
        os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.flow._edit(3, NEW)
        self.resume('continue_checkpoint')
        self.assertEqual(len(self.effects), 1)
        view = self.verify()
        self.assertIn(NEW, view)
        self.assertIn('ProfileUpdate1138', view)
        self.assertNotIn('ProfileBefore1138', view)

    def test_resume_preserves_completed_effect_before_checkpoint(self):
        self.pause(checkpoint=False)
        self.flow._delete(3)
        self.resume('replay_model_tool_response')
        self.assertEqual(len(self.effects), 1)
        self.verify()

    def test_old_pending_send_never_starts(self):
        self.pause(unstarted=True)
        self.flow._edit(3, NEW)
        self.resume('replay_model_tool_response')
        self.assertFalse(self.effects)
        self.assertIn('refused', self.verify())

    def test_started_effect_without_receipt_is_not_a_refusal(self):
        def gap(text):
            self.effect(text)
            raise Crash
        # Interrupt immediately after durable admission, without claiming
        # either success or failure for that already-started send.
        start = self.manager.start_tool

        def interrupt(*args, **kw):
            result = start(*args, **kw)
            if args[1] == 'first':
                gap(**args[3])
            return result

        with patch.object(self.manager, 'start_tool', interrupt), self.assertRaises(Crash):
            self.turn()
        self.addCleanup(live.flow.work_loop.release, self.rid)
        self.manager.recover(run_ids=[self.rid])
        self.flow._edit(3, NEW)
        report = agent.resume_durable_run(self.rid)
        self.assertEqual(report['status'], 'failed', report)
        self.assertEqual(len(self.effects), 1)
        self.assertEqual(len(self.requests), 1)
        self.assertIn('first', self.manager.outstanding_tools(self.rid))
        self.assertFalse(any(row['kind'] == 'tool_result' for row in self.manager.iter_events(self.rid)))

    def test_profile_handoff_not_requoted_after_replacement(self):
        self.case._dispatch(self.case._wake(3, OLD), 'copied ProfileBefore1138')
        self.path.write_bytes(b'ProfileUpdate1138')
        self.flow._msg(4, 'after editing')
        view = self.case._dispatch(self.case._wake(4, 'after editing'), 'done')
        self.assertIn('ProfileUpdate1138', view)
        self.assertNotIn('ProfileBefore1138', view)

    def test_inert_refusal_survives_second_crash(self):
        self.pause(unstarted=True)
        self.flow._edit(3, NEW)
        store = self.manager.store_result

        def interrupt(*a, **kw):
            if kw.get('call_id') == 'first':
                raise Crash
            return store(*a, **kw)

        with patch.object(self.manager, 'store_result', interrupt), self.assertRaises(Crash):
            agent.resume_durable_run(self.rid)
        self.manager.recover(run_ids=[self.rid])
        self.resume('replay_model_tool_response')
        self.assertFalse(self.effects)
        self.assertIn('refused', self.verify())

    def test_v2_second_edit_after_refresh_before_provider(self):
        import tool_profile
        tool_profile.initialize(ml.BASE, deploy_sha='1'*40, catalog=[{'name': 'reply'}])
        ledger = tool_profile.load(ml.BASE)
        with patch.object(tool_profile, 'load', return_value=ledger):
            self.pause()
        previous = run_resume.plan_resume(self.manager, self.rid).checkpoint
        self.assertEqual(previous['schema'], run_resume.CHECKPOINT_SCHEMA_V2)
        self.flow._edit(3, NEW)
        store = self.manager.store_result

        def race(*a, **kw):
            result = store(*a, **kw)
            if kw.get('event_kind') == 'model_input':
                self.path.write_bytes(b'ProfileFinal1138')
            return result

        with patch.object(self.manager, 'store_result', race):
            report = agent.resume_durable_run(self.rid)
        self.assertEqual(report['status'], 'failed', report)
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'paused')
        self.assertEqual(len(self.requests), 1)
        self.resume('continue_checkpoint')
        view = self.verify()
        self.assertIn('ProfileFinal1138', view)
        self.assertIn(NEW, view)
        self.assertEqual(len(self.effects), 1)

    def test_unavailable_profile_holds_then_recovers_without_resending(self):
        self.pause()
        self.path.write_bytes(b'\xff')
        report = agent.resume_durable_run(self.rid)
        self.assertEqual(report['status'], 'failed', report)
        self.assertEqual(self.manager.manifest(self.rid)['status'], 'paused')
        self.assertEqual(len(self.requests), 1)
        self.path.unlink()
        self.resume('continue_checkpoint')
        self.assertEqual(len(self.effects), 1)
        self.assertNotIn('ProfileBefore1138', str(self.requests[1]))
        self.assertIn(OLD, str(self.requests[1]))

    def test_unrelated_edit_and_new_message_keep_exact_checkpoint(self):
        self.pause()
        self.flow._edit(3, 'other', chat=OTHER)
        self.flow._msg(4, 'later')
        plan = run_resume.plan_resume(self.manager, self.rid)
        self.resume('continue_checkpoint')
        self.assertEqual(self.requests[1]['messages'], plan.checkpoint['messages'])
        self.assertEqual(self.requests[1]['system'], plan.checkpoint['system'])
        self.assertIn('tool echoed ' + OLD, str(self.requests[1]))
        self.assertEqual(len(self.effects), 1)

    def test_revoked_hint_and_its_assistant_copy_do_not_leak(self):
        self.quotation = 'COLDQUOTE'
        source = self.flow._msg(4, 'FIRST_FRAME COLDQUOTE')
        self.flow._msg(5, 'second')
        draft = ml.group_compact_prepare(ROOM, 4, 5)
        self.assertTrue(draft.get('ok'), draft)
        result = ml.group_compact_write(ROOM, draft['snapshot'], 'we made a plan')
        self.assertTrue(result.get('ok'), result)
        self.store.select(ROOM, [(source['id'], [])])
        self.pause()
        self.assertIn('COLDQUOTE', str(self.requests[0]))
        self.store.revoke(ROOM, source['id'])
        self.resume('continue_checkpoint')
        self.assertNotIn('COLDQUOTE', str(self.requests[1]))
        self.assertIn(OLD, str(self.requests[1]))
        self.assertEqual(len(self.effects), 1)
