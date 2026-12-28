"""Exercise the installed asynchronous speak hand and its durable job boundary.

Hélène owns delivery; it does not expose the server's split generate/send API.
Only the inference and transport endpoints below are synthetic.
"""
from contextlib import nullcontext
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from localharness import speech_bridge, speech_client, speech_protocol as ipc


class ApplicationSpeech(unittest.TestCase):
    def setUp(self):
        self.tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.tree / 'helene.json'
        self.config.write_text(json.dumps({'voice': {'speak': True, 'voice': 'xtts'}}))
        self.identity = hashlib.sha256(b'run:call').hexdigest()[:32]
        self.entered, self.release = threading.Event(), threading.Event()
        self.cancelled = False
        self.guard = Mock(side_effect=lambda text, *a, **k: text)
        self.agent = SimpleNamespace(
            tool_speak=None, TOOL_IMPL={}, guard_outbound_reply=self.guard,
            _TURN_CHANNEL=ContextVar('channel', default=SimpleNamespace(chat_id='777')),
            run_context=SimpleNamespace(current_run=lambda: SimpleNamespace(run_id='run')),
            current_tool_execution=lambda: {'call_id': 'call'},
            _runs=lambda: SimpleNamespace(manifest=lambda rid: {'cancelled': self.cancelled}))
        self.boundary = SimpleNamespace(cancelled=lambda state: state['cancelled'],
                                        delivery=lambda *a: nullcontext(not self.cancelled))
        self.send = Mock(return_value='accepted:71')
        self.enterContext(patch.object(ipc, 'blocked', return_value=False))
        self.producer = self.enterContext(patch.object(speech_client, 'synthesize', side_effect=self.produce))
        self.service = speech_bridge.install(self.agent, self.tree, self.config, boundary=self.boundary,
                                             owner=SimpleNamespace(LOCK=threading.RLock()), deliver=self.send)
        self.addCleanup(self.service.close)
        self.addCleanup(self.release.set)
        self.speak = self.agent.TOOL_IMPL['speak']

    def produce(self, text, tree, output, *, request_id, **kwargs):
        self.entered.set()
        if not self.release.wait(10):
            raise TimeoutError('fixture did not release')
        # Even a producer that ignores its stop callback must not cause a late send.
        output.mkdir(parents=True, exist_ok=True)
        path = output / (request_id + '.ogg')
        path.write_bytes(b'controlled audio')
        return SimpleNamespace(path=path)

    def finish(self):
        self.release.set()
        deadline = time.monotonic() + 10
        while self.service.pending.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.service.pending.unfinished_tasks, 0)
        return ipc.read(self.service.home / (self.identity + '.json'))

    def test_submission_precedes_audio_and_delivery_is_once_per_bound_call(self):
        self.assertIn(self.identity, self.speak('Exact text', 'caption'))
        self.assertTrue(self.entered.wait(5))
        self.send.assert_not_called()
        self.assertEqual([c.args[0] for c in self.guard.call_args_list], ['Exact text', 'caption'])
        self.assertIn(self.identity, self.speak('Exact text', 'caption'))
        self.assertNotIn(self.identity, self.speak('changed', 'caption'))
        self.agent._TURN_CHANNEL.set(SimpleNamespace(chat_id='888'))
        self.assertNotIn(self.identity, self.speak('Exact text', 'caption'))
        receipt = self.finish()
        self.assertEqual(receipt['status'], 'delivered')
        self.assertEqual(receipt['receipt'], 'accepted:71')
        self.producer.assert_called_once()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]['chat_id'], '777')
        self.assertEqual(self.send.call_args.args[0]['id'], self.identity)

    def test_changed_caption_is_refused_before_synthesis(self):
        self.guard.side_effect = lambda text, *a, **k: text if text != 'caption' else 'rewritten'
        self.assertIn(self.identity, self.speak('Exact text', 'caption'))
        receipt = self.finish()
        self.assertEqual((receipt['status'], receipt['error_phase']), ('failed', 'preparing'))
        self.producer.assert_not_called()
        self.send.assert_not_called()

    def test_cancellation_discards_late_audio(self):
        self.assertIn(self.identity, self.speak('Exact text'))
        self.assertTrue(self.entered.wait(5))
        self.cancelled = True
        self.assertEqual(self.finish()['status'], 'cancelled')
        self.send.assert_not_called()
        self.assertFalse(list((self.tree / 'media/tts').glob('*.ogg')))

    def test_delivery_without_receipt_is_unknown_and_never_automatically_repeated(self):
        self.send.return_value = None
        self.assertIn(self.identity, self.speak('Exact text'))
        self.assertEqual(self.finish()['status'], 'unknown')
        self.assertIn(self.identity, self.speak('Exact text'))
        self.assertEqual(self.finish()['status'], 'unknown')
        self.send.assert_called_once()
        self.producer.assert_called_once()
