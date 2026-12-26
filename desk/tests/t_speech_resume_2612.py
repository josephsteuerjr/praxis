"""Restart at each side of the XTTS delivery boundary, without a live voice provider."""
from contextlib import nullcontext
from contextvars import ContextVar
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK / 'localharness')]
from localharness import owner_stop, speech_bridge, speech_client, speech_protocol as ipc
from deskd import rooms


class Crash(BaseException):
    pass


class SpeechRestart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Path(tmp.name)
        self.config = self.tree / 'helene.json'
        self.cfg = {'owner': {'name': 'local'}, 'voice': {'speak': True, 'voice': 'xtts'}}
        self.config.write_text(json.dumps(self.cfg), encoding='utf8')
        self.chat = rooms.create(self.tree, 'Test')['peer_id']
        self.run = {'status': 'done', 'context': {'run_id': 'run', 'origin_chat_id': self.chat,
                                                  'delivery_chat_id': self.chat}}
        self.guard = Mock(side_effect=lambda text, *a, **kw: text)
        self.sent = []
        self.path = self.tree / 'media/tts' / ('a' * 32 + '.ogg')
        self.path.parent.mkdir(parents=True)
        self.enterContext(patch.object(ipc, 'blocked', return_value=False))
        self.make = self.enterContext(patch.object(speech_client, 'synthesize', side_effect=self.produce))

    def produce(self, text, tree, directory, **options):
        self.assertEqual('xtts', options['configuration']()['voice']['voice'])
        self.path.write_bytes(b'synthetic')
        return NS(path=self.path)

    def install(self):
        ctx = NS(chat_id=self.chat, is_dm=True, owner=True)
        agent = NS(tool_speak=None, _TURN_CHANNEL=ContextVar('channel', default=ctx),
                   run_context=NS(current_run=lambda: NS(run_id='run')),
                   current_tool_execution=lambda: {'call_id': 'speech'},
                   _runs=lambda: NS(manifest=lambda rid: self.run), guard_outbound_reply=self.guard)
        boundary = NS(cancelled=lambda state: state['status']=='cancelled',
                      delivery=lambda *a: nullcontext(True))
        def deliver(job, audio, check):
            check()
            self.sent.append((job['chat_id'], job['caption'], audio.path.read_bytes()))
            return 'receipt:1'
        service = speech_bridge.install(agent, self.tree, self.config, boundary=boundary,
                                        owner=NS(LOCK=threading.RLock()), deliver=deliver)
        self.addCleanup(service.close)
        return service

    def interrupt(self, phase):
        service = self.install()
        service.home.mkdir(parents=True, exist_ok=True)
        with patch.object(service, 'start'):
            service.submit('one', 'точно {caption}', identity='b'*32, run_id='run', chat_id=self.chat)
        job, ctx = service.pending.get_nowait()
        self.receipt = service.home / (job['id'] + '.json')
        original = service._update
        def save(row, **fields):
            result = original(row, **fields)
            if fields['status'] == phase:
                raise Crash
            return result
        if phase != 'queued':
            with patch.object(service, '_update', side_effect=save), self.assertRaises(Crash):
                ctx.run(service._perform, job)
        # A killed process never ran its finally block.
        if phase in ('prepared', 'delivering'):
            self.path.write_bytes(b'synthetic')
        self.assertEqual(phase, ipc.read(self.receipt)['status'])
        service.close()
        self.make.reset_mock()
        self.guard.reset_mock()

    def restart(self):
        service = self.install()
        service.start()
        service.pending.join()
        service.close()
        self.guard.assert_not_called()
        return ipc.read(self.receipt)

    def test_after_guard_resume_once_even_with_no_new_speech_submission(self):
        self.interrupt('generating')
        self.assertEqual('receipt:1', self.restart()['receipt'])
        self.assertEqual('delivered', self.restart()['status'])
        self.make.assert_called_once()
        self.assertEqual([(self.chat, 'точно {caption}', b'synthetic')], self.sent)

    def test_ready_file_reused_without_provider_or_context(self):
        self.interrupt('prepared')
        self.assertEqual('delivered', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([(self.chat, 'точно {caption}', b'synthetic')], self.sent)
        self.assertFalse(self.path.exists())

    def test_changed_audio_never_sent_or_regenerated(self):
        self.interrupt('prepared')
        self.path.write_bytes(b'changed')
        self.assertEqual('failed', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_delivery_intent_is_already_uncertain(self):
        self.interrupt('delivering')
        self.assertEqual('unknown', self.restart()['status'])
        self.assertEqual('unknown', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_fish_even_before_post_never_replayed(self):
        self.cfg['voice']['voice'] = 'fish'
        self.config.write_text(json.dumps(self.cfg), encoding='utf8')
        self.interrupt('generating')
        self.assertEqual('unknown', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_invalid_approval_legacy_or_missing_guard_stays_unknown(self):
        self.interrupt('generating')
        job = ipc.read(self.receipt)
        for change in ({'text':'replacement'}, {'schema':1}, {'status':'queued'},
                       {'status':'preparing'}, {'receipt':'accepted'}, {'window_owner':None}):
            ipc.write(self.receipt, dict(job, **change))
            self.assertEqual('unknown', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_changed_run_room_control_and_selection_fence_even_approved_jobs(self):
        self.interrupt('generating')
        job = ipc.read(self.receipt)
        for status in ('in_doubt', 'cancelled', 'failed', 'running'):
            self.run['status'] = status
            ipc.write(self.receipt, job)
            self.assertEqual('cancelled', self.restart()['status'])
        self.run['status'] = 'done'
        self.run['context']['delivery_chat_id'] = 'window'
        ipc.write(self.receipt, job)
        self.assertEqual('cancelled', self.restart()['status'])
        self.run['context']['delivery_chat_id'] = self.chat
        owner_stop.change_pause(self.tree, True)
        control = owner_stop.change_pause(self.tree, False)
        ipc.write(self.receipt, job)
        self.assertEqual('cancelled', self.restart()['status'])
        job['control'] = control['id']
        self.cfg['voice']['voice'] = 'fish'
        self.config.write_text(json.dumps(self.cfg), encoding='utf8')
        ipc.write(self.receipt, job)
        self.assertEqual('cancelled', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_stale_window_or_account_transport_never_reopens(self):
        self.interrupt('generating')
        rooms.delete(self.tree, self.chat)
        self.assertEqual('cancelled', self.restart()['status'])
        self.assertFalse(rooms.archive_path(self.tree, self.chat).exists())
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_telegram_does_not_fall_back_to_window(self):
        self.chat = '-1007__topic__123'
        self.run['context'].update(origin_chat_id=self.chat, delivery_chat_id=self.chat)
        self.interrupt('generating')
        self.assertEqual('unknown', self.restart()['status'])
        self.make.assert_not_called()
        self.assertEqual([], self.sent)
