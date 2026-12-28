"""Bounded metadata-only availability cue on the existing hourly wake."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import perception
import epoch_repair


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = patch.object(perception, "BASE", Path(self.tmp.name))
        self.base.start()
        self.addCleanup(self.base.stop)
        def clear_health_cache():
            key = str(perception._health_path())
            perception._HEALTH_PENDING.pop(key, None)
            perception._HEALTH_FLUSHED.pop(key, None)
        self.addCleanup(clear_health_cache)
        self.clock = patch.object(perception.time, "time", return_value=1000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def cue(self, **kw):
        return perception.chat_availability(**dict(
            connected=kw.get("connected", True),
            expected_disconnect=kw.get("expected_disconnect", False),
            epoch_status=kw.get("epoch_status", {"pending": 0, "blocked": 0})))

    def advance(self, seconds):
        self.now.return_value += seconds

    def test_fresh_history_threshold_restart_dedup_and_rearm(self):
        self.assertIsNone(self.cue())
        self.advance(10799)
        self.assertIsNone(self.cue())
        self.advance(1)
        key, text = self.cue()
        self.assertIn('"silence_since": 1000', text)
        self.assertIn('transport_quiet_not_proof_of_empty_chats', text)
        # Preparation is not delivery; failed/deferred windows must not eat the cue.
        self.assertEqual(key, self.cue()[0])
        perception.acknowledge_chat_availability(key)
        self.advance(3600)
        self.assertIsNone(self.cue())
        self.assertEqual(key, json.loads(perception._health_path().read_text())["acknowledged"])
        perception.note_chat_activity("signal", kind="room")
        self.assertIsNone(self.cue())
        self.advance(10800)
        self.assertNotEqual(key, self.cue()[0])

    def test_filtered_saved_and_transport_are_not_empty_chats(self):
        self.cue()
        self.advance(100)
        perception.note_chat_activity("raw", kind="room")
        perception.note_chat_activity("saved", kind="room")
        self.advance(10700)
        key, text = self.cue()
        self.assertIn('received_without_room_signal', text)
        self.assertIn('"last_room_saved": 1100', text)
        perception.acknowledge_chat_availability(key)
        # More filtered events must not repeat this same episode.
        perception.note_chat_activity("raw", kind="room")
        self.advance(3600)
        self.assertIsNone(self.cue())
        self.assertIn('transport_disconnected', self.cue(connected=False)[1])
        self.assertIn('transport_intentionally_off', self.cue(expected_disconnect=True)[1])

    def test_context_failure_priority_and_unknown(self):
        self.cue()
        self.advance(10800)
        self.assertIn('saved_incoming_context_blocked', self.cue(
            epoch_status={"pending": 1, "blocked": 1})[1])
        self.assertIn('context_status_unknown', self.cue(
            epoch_status={"error": "JSONDecodeError"})[1])

    def test_epoch_status_includes_blocked_without_pending_side_effects(self):
        rows = [dict(event="parked", id="a", chat="x", at=1),
                dict(event="blocked", chat="x", at=2),
                dict(event="parked", id="b", chat="y", at=3)]
        with patch.object(epoch_repair, "_guard") as guard, patch.object(
                epoch_repair, "_rows", return_value=rows):
            status = epoch_repair.availability_status()
        self.assertEqual((status["pending"], status["blocked"]), (2, 1))
        with patch.object(epoch_repair, "_guard"), patch.object(
                epoch_repair, "_rows", side_effect=ValueError("corrupt")):
            self.assertEqual(epoch_repair.availability_status()["error"], "ValueError")


    def test_dm_every_two_hours_does_not_mask_room_silence(self):
        self.cue()
        for _ in range(3):
            self.advance(7200)
            for kind in ("dm", "owner_dm", "broadcast"):
                for stage in ("raw", "saved", "signal"):
                    perception.note_chat_activity(stage, kind=kind)
            cue = self.cue()
            if self.now.return_value >= 11800:
                self.assertIn('transport_quiet_not_proof_of_empty_chats', cue[1])
                self.assertNotIn('room_received_without_room_signal', cue[1])
                self.assertIn('"silence_since": 1000', cue[1])
        self.assertIn('last_owner_dm_signal', cue[1])

    def test_typed_corrupt_state_recovers_and_stays_recovered(self):
        path = perception._health_path()
        path.parent.mkdir(parents=True)
        bad = ['{', '[]', 'null', '3',
               '{"version":2,"observed_since":1e100}',
               '{"version":2,"observed_since":' + '9'*400 + '}', '{"version":2,"observed_since":"x"}',
               '{"version":2,"observed_since":NaN}',
               '{"version":2,"last_room_signal":Infinity}',
               '{"version":2,"last_dm_raw":-1}',
               '{"version":2,"acknowledged":[]}',
               '{"version":2,"observed_since":true}']
        for text in bad:
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertLogs('praxis-perception', level='WARNING'):
                    self.assertIsNone(self.cue())
                data = json.loads(path.read_text())
                self.assertEqual(data['observed_since'], 1000)
                self.assertIn('recovery', data)
                self.advance(10800)
                self.assertIsNotNone(self.cue())
                self.now.return_value = 1000

    def test_write_failure_retains_pending_and_retries(self):
        with patch.object(perception.os, 'replace', side_effect=OSError('read only')):
            with self.assertRaises(OSError):
                perception.note_chat_activity('signal', kind='room')
        self.assertIn(str(perception._health_path()), perception._HEALTH_PENDING)
        with patch.object(perception, '_health_save') as save:
            for _ in range(20):
                perception.note_chat_activity('raw', kind='room')
            save.assert_not_called()  # failed flush also throttles event retries
        self.assertEqual(list(perception._health_path().parent.glob('.chat-health-*')), [])
        self.cue()
        data = json.loads(perception._health_path().read_text())
        self.assertEqual(data['last_room_signal'], 1000)
        self.assertNotIn(str(perception._health_path()), perception._HEALTH_PENDING)

    def test_coalesces_and_pulse_flushes_with_explicit_restart_loss(self):
        with patch.object(perception.time, 'monotonic', return_value=10) as mono, patch.object(
                perception, '_health_save', wraps=perception._health_save) as save:
            for i in range(100):
                perception.note_chat_activity('raw', kind='room', now=1000+i)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(json.loads(perception._health_path().read_text())['last_room_raw'], 1000)
            # Simulated restart loses only pending metadata, not durable state.
            perception._HEALTH_PENDING.pop(str(perception._health_path()))
            self.cue()
            self.assertEqual(json.loads(perception._health_path().read_text())['last_room_raw'], 1000)
            mono.return_value = 71
            perception.note_chat_activity('raw', kind='room', now=1200)
            self.assertEqual(save.call_count, 3)

    def test_cross_process_updates_merge_not_overwrite(self):
        import subprocess
        import sys
        code = """import sys
sys.path.insert(0,sys.argv[3])
import perception
from pathlib import Path
perception.BASE = Path(sys.argv[1])
for n in range(10):
    perception.note_chat_activity('signal', kind=sys.argv[2], now=1000+n)
    perception.chat_availability(connected=True, expected_disconnect=False,
                                epoch_status={}, now=1010)
"""
        children = [subprocess.Popen([sys.executable, '-c', code, self.tmp.name, kind, str(Path(__file__).parent)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    for kind in ('room', 'dm', 'owner_dm')]
        try:
            for child in children:
                out, err = child.communicate(timeout=30)
                self.assertEqual(child.returncode, 0, out + err)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
        data = json.loads(perception._health_path().read_text())
        for kind in ('room', 'dm', 'owner_dm'):
            self.assertEqual(data[f'last_{kind}_signal'], 1009)
        self.assertEqual(list(perception._health_path().parent.glob('.chat-health-*')), [])


@unittest.skip("Server MTProto on_new and hourly chat-health acknowledgement, not installed by desktop")
class RunnerHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Execute actual runner functions/notice branch without importing live client.
        import ast
        import asyncio
        import logging
        import time
        from types import SimpleNamespace
        from unittest.mock import Mock
        source = Path('mtproto_runner.py').read_text()
        tree = ast.parse(source)
        self.env = dict(asyncio=asyncio, time=time, perception=perception, OWNER_ID=42,
                        log=logging.getLogger('chat-health-test'))
        wanted = {'_chat_health_kind', '_note_chat_health', '_complete_chat_health'}
        nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name in wanted]
        on_new = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'on_new')
        branch = next(n for n in on_new.body if isinstance(n, ast.If)
                      and isinstance(n.test, ast.Name) and n.test.id == 'notice_kind')
        fn = ast.parse('async def notice_probe(): pass').body[0]
        fn.body = [branch]
        nodes.append(fn)
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                     'mtproto_runner.py', 'exec'), self.env)
        self.event = SimpleNamespace

    def test_local_kind_distinguishes_owner_dm_and_broadcast(self):
        f = self.env['_chat_health_kind']
        self.assertEqual(f(self.event(is_private=True, chat_id=42)), 'owner_dm')
        self.assertEqual(f(self.event(is_private=True, chat_id=43)), 'dm')
        self.assertEqual(f(self.event(is_private=False, is_group=True, chat=None)), 'room')
        self.assertEqual(f(self.event(is_private=False, is_group=True,
                         chat=self.event(broadcast=True))), 'broadcast')
        self.assertEqual(f(self.event(is_private=False, chat=None)), 'unknown')

    async def test_failing_health_still_calls_existing_notice(self):
        from core import notices
        from unittest.mock import Mock
        self.env.update(notice_kind='dm', health_kind='owner_dm', chat_id='42',
                        topic_title='', name='test', mid=1, body='test',
                        is_private=True, message_ts=1000, is_owner=True)
        with patch.object(perception, 'note_chat_activity', side_effect=OSError('health failed')), patch.object(
                notices, 'note_incoming') as note:
            with self.assertLogs('chat-health-test', level='ERROR'):
                await self.env['notice_probe']()
            note.assert_called_once()
            self.assertTrue(note.call_args.kwargs['is_owner_dm'])

    async def test_failed_deferred_and_normal_window_completion_not_exposure(self):
        with patch.object(perception, 'acknowledge_chat_availability') as ack:
            for outcome in (None, False):
                await self.env['_complete_chat_health'](outcome, ('key', 'cue'))
                ack.assert_not_called()
            await self.env['_complete_chat_health'](True, ('key', 'cue'))
            ack.assert_called_once_with('key')
        with patch.object(perception, 'acknowledge_chat_availability', side_effect=OSError):
            with self.assertLogs('chat-health-test', level='ERROR'):
                await self.env['_complete_chat_health'](True, ('key', 'cue'))


if __name__ == "__main__":
    unittest.main()
