"""Real clock → native generation → explicit admission → mocked MTProto calls."""
import asyncio
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import codex_voice_producer
from test_codex_voice import AUDIO, DONE, MODEL, client, stream_response
from test_codex_voice_jobs import fixture_encoder
import xtts_intent


@unittest.skipUnless(os.getenv('PRAXIS_TEST'), 'run under the Praxis test sandbox')
class NativeRunner(unittest.TestCase):
    def setUp(self):
        import mtproto_runner as runner
        from test_codex_agent import NativeTools
        from telethon.tl import types
        self.runner = runner
        fixture = self.fixture = NativeTools()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.choose()
        self.rpc = AsyncMock(return_value=True)
        self.rpc.get_input_entity.return_value = types.InputPeerSelf()
        self.rpc._get_response_message = Mock(return_value=SimpleNamespace(id=123))
        self.rpc._parse_message_text.return_value = ('', [])
        self.relay = Mock(side_effect=lambda _: stream_response(AUDIO, DONE))
        self.enterContext(patch('xtts_generations.Generations', return_value=fixture.store))
        self.emit = self.enterContext(patch.object(fixture.store, 'emit_result'))
        self.enterContext(patch.object(codex_voice_producer, 'VoiceClient', return_value=client(self.relay)))
        self.enterContext(patch.object(codex_voice_producer, '_encode', fixture_encoder))
        self.enterContext(patch.multiple(runner, _media_spool=Mock(return_value=fixture.spool),
            _buf_push_admitted=AsyncMock(), _resolve_entity=AsyncMock(return_value=777),
            _VOICE_GENERATING={}, _passing={'777'}, _MEDIA_SENDING=set(), _MEDIA_ACCEPTED={},
            _SPEECH_PREPARING={}, _PREUPLOADED_SPEECH={}, _meta={}, client=self.rpc))

    def generate(self):
        fixture = self.fixture
        generated = fixture.call('generate_voice', text='Только эти слова.', provider='codex',
                                 author=MODEL, call_id='synthesis')
        self.assertFalse(fixture.outbound)
        return generated['generation_id']

    def tick(self, identity):
        async def exercise():
            await self.runner._voice_jobs_once()
            self.assertEqual(list(self.runner._VOICE_GENERATING), [identity])
            await self.runner._VOICE_GENERATING[identity]
        asyncio.run(exercise())

    def stage_pending(self):
        import agent
        identity = self.generate()
        fixture = self.fixture
        delivery = fixture.call('send_voice', generation_id=identity, call_id='send')
        self.assertEqual(delivery['delivery'], 'staged')
        item, = fixture.outbound
        fixture.spool.enqueue(item)
        agent.run_delivery_started(fixture.run.run_id, chat_id='777', text_chars=0,
                                   media_count=1, media_queue_ids=[item.queue_id])
        return identity, item

    def admit(self):
        import agent
        fixture = self.fixture
        identity, item = self.stage_pending()
        self.tick(identity)
        self.assertEqual(fixture.store.read(identity)['state'], 'ready')
        self.emit.assert_called_once_with(identity)
        self.relay.assert_called_once()
        self.rpc.assert_not_called()
        self.assertTrue(agent.run_telegram_delivery_may_send(item.run_id, '777',
                        queue_id=item.queue_id, scope=item.scope))
        async def dispatch():
            self.assertFalse(await self.runner._attempt_queued_media(777, item, ctx=fixture.ctx))
            await self.runner._SPEECH_PREPARING[item.queue_id]
        asyncio.run(dispatch())
        return item

    def assert_delivered(self, item):
        self.assertFalse(self.fixture.spool.pending())
        row, = self.fixture.spool.outbox_results('delivered')
        self.assertEqual(row['queue_id'], item.queue_id)
        self.assertEqual(row['result']['message_id'], 123)
        self.assertNotIn(item.queue_id, self.runner._PREUPLOADED_SPEECH)
        rows = self.fixture.manager.events(item.run_id)
        self.assertEqual(sum(r.get('kind') == 'tool_result' and r.get('name') == 'telegram-media'
                             for r in rows), 1)

    def test_explicit_delivery_reuses_upload_and_publishes_only_after_success(self):
        from telethon.tl import functions, types
        item = self.admit()
        self.rpc._file_to_media.assert_not_called()
        requests = [r.args[0] for r in self.rpc.await_args_list]
        self.assertEqual(len(requests), 2)
        self.assertIsInstance(requests[0], functions.upload.SaveBigFilePartRequest)
        self.assertIsInstance(requests[1], functions.messages.SendMediaRequest)
        self.assertTrue(any(isinstance(a, types.DocumentAttributeAudio) and a.voice
                            for a in requests[1].media.attributes))
        self.assert_delivered(item)

    def test_resume_expired_age_before_preparation_waits_for_producer_once(self):
        from speech_backend import SpeechStore
        from telethon.tl import functions
        identity, item = self.stage_pending()
        spool = self.fixture.spool
        store = SpeechStore()
        store.mutate(enabled=False, actor='owner', request_id='1'*32)
        old = time.time() - spool.ttl_seconds - 10
        os.utime(item.path, (old, old))

        async def scan_pending():
            await self.runner._media_cleanup_once()
            self.assertTrue(item.path.exists())
            self.assertEqual([x.queue_id for x in spool.pending()], [item.queue_id])
            self.assertIsNone(xtts_intent.prepared(spool, item))
            self.assertFalse(spool.outbox_results('expired'))
            self.rpc.assert_not_called()
            self.relay.assert_not_called()

        async def exercise():
            await self.runner._voice_jobs_once()
            self.assertEqual(self.fixture.store.read(identity)['state'], 'paused')
            await scan_pending()
            self.assertFalse(self.runner._SPEECH_PREPARING)
            store.mutate(enabled=True, actor='owner', request_id='2'*32)
            await scan_pending()
            worker = self.runner._SPEECH_PREPARING[item.queue_id]
            await scan_pending()
            self.assertIs(self.runner._SPEECH_PREPARING[item.queue_id], worker)
            self.assertFalse(worker.done())
            await self.runner._voice_jobs_once()
            await self.runner._VOICE_GENERATING[identity]
            await asyncio.wait_for(worker, 15)
            await self.runner._media_cleanup_once()

        asyncio.run(exercise())
        self.assert_delivered(item)
        self.relay.assert_called_once()
        self.assertEqual([type(call.args[0]) for call in self.rpc.await_args_list], [
            functions.upload.SaveBigFilePartRequest, functions.messages.SendMediaRequest])

    def test_overage_intent_survives_preparation_backoff(self):
        _, item = self.stage_pending()
        spool = self.fixture.spool
        old = time.time() - spool.ttl_seconds - 10
        os.utime(item.path, (old, old))
        with patch.object(xtts_intent, 'time') as clock:
            clock.time.return_value = time.time()
            xtts_intent.defer(spool, item, 'busy')
            asyncio.run(self.runner._media_cleanup_once())
        self.assertFalse(self.runner._SPEECH_PREPARING)
        self.assertEqual([x.queue_id for x in spool.pending()], [item.queue_id])
        self.assertFalse(spool.outbox_results('expired'))
        self.rpc.assert_not_called()

    def test_part_timeout_retries_identical_part_not_publication_or_synthesis(self):
        from telethon.tl import functions
        self.rpc.side_effect = [TimeoutError(), True, True]
        item = self.admit()
        self.assert_delivered(item)
        first, retry, send = [c.args[0] for c in self.rpc.await_args_list]
        self.assertIsInstance(first, functions.upload.SaveBigFilePartRequest)
        self.assertEqual(bytes(first), bytes(retry))
        self.assertIsInstance(send, functions.messages.SendMediaRequest)
        self.relay.assert_called_once()

    def test_pause_at_peer_lookup_and_reupload_holds_until_explicit_resume(self):
        self.check_pause_on_reupload(timeout=False)

    def test_pause_during_failed_reupload_preserves_old_attachment(self):
        self.check_pause_on_reupload(timeout=True)

    def check_pause_on_reupload(self, *, timeout):
        from speech_backend import SpeechStore
        from telethon.tl import functions, types
        store = SpeechStore()
        def pause_at_lookup(entity):
            store.mutate(enabled=False, actor='owner', request_id='1'*32)
            return types.InputPeerSelf()
        self.rpc.get_input_entity.side_effect = pause_at_lookup
        item = self.admit()
        self.rpc.get_input_entity.assert_awaited_once()
        self.assertEqual(self.rpc.await_count, 1)  # upload, no publication
        self.rpc.get_input_entity.side_effect = None
        self.assertTrue(self.fixture.spool.pending())
        prepared = xtts_intent.prepared(self.fixture.spool, item)
        self.assertTrue(prepared.path.exists())
        old = time.time() - self.fixture.spool.ttl_seconds - 10
        for path in (item.path, prepared.path):
            os.utime(path, (old, old))
        def reupload(*args, **kwargs):
            store.mutate(enabled=False, actor='owner', request_id='3'*32)
            if timeout:
                raise TimeoutError('no upload response')
            return None, types.InputMediaEmpty(), None
        self.rpc._file_to_media.side_effect = reupload
        store.mutate(enabled=True, actor='owner', request_id='2'*32)
        asyncio.run(self.runner._media_cleanup_once())
        self.rpc._file_to_media.assert_awaited_once()
        self.assertEqual(self.rpc.await_count, 1)
        self.assertTrue(item.path.exists())
        self.assertTrue(prepared.path.exists())
        self.assertFalse(self.fixture.spool.outbox_results('expired'))
        self.rpc._file_to_media.side_effect = None
        self.rpc._file_to_media.return_value = None, types.InputMediaEmpty(), None
        store.mutate(enabled=True, actor='owner', request_id='4'*32)
        asyncio.run(self.runner._media_cleanup_once())
        self.assertEqual(self.rpc.await_count, 2)
        self.assertIsInstance(self.rpc.await_args.args[0], functions.messages.SendMediaRequest)
        self.assert_delivered(item)
        self.relay.assert_called_once()

    def test_missing_historical_profile_is_terminal_and_does_not_starve_next_job(self):
        from fish_tts_client import FishProfile
        store = self.fixture.store
        old = store.submit('test', run_id='past', call_id='old',
                           channel={'chat_id': '777', 'scope': 'owner'},
                           selection=FishProfile('missing').selection())['generation_id']
        new = self.generate()
        self.tick(old)
        self.assertEqual(store.read(old)['state'], 'failed')
        self.relay.assert_not_called()
        self.tick(new)
        self.assertEqual(store.read(new)['state'], 'ready')
        self.relay.assert_called_once()
