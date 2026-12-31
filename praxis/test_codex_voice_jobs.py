"""Offline native synthesis, job custody and the existing Telegram spool."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import codex_voice_producer as producer
from codex_voice import MODELS, VoiceError
from media import MediaSpool
from speech_backend import CodexProfile, SpeechStore, client_for, describe, selected
from test_codex_voice import AUDIO, DONE, MODEL, client, stream_response
from test_fish_tts import ogg_fixture
from xtts_generations import Generations, process_owner
import xtts_intent
from xtts_protocol import XttsError, read_intent
from xtts_stream_upload import upload, verify_request


def fixture_encoder(pcm, output):
    for _ in pcm:
        output.write(ogg_fixture())


class NativeJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='native-speech-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        env = mock.patch.dict(os.environ, {'PRAXIS_BASE': str(self.base), 'PRAXIS_VOICE_KEY': ''})
        env.start()
        self.addCleanup(env.stop)
        self.settings = SpeechStore()
        self.store = Generations()
        self.spool = MediaSpool(self.base / 'media')
        self.bind = dict(provider='codex', profile=CodexProfile('ash'), request_id='1'*32,
                         actor='test:local', expected_revision='legacy-xtts')
        self.first = self.settings.mutate(**self.bind)

    def submit(self, model=MODEL, call='utterance'):
        return self.store.submit('Только эти слова.', run_id='author', call_id=call,
                                 channel={'chat_id': '777', 'scope': 'owner', 'is_dm': True},
                                 selection=selected(model=model))

    def execute(self, job, handler, *, real=False):
        adapter = client_for(job['request'], self.base)
        with mock.patch.object(producer, 'VoiceClient', return_value=client(handler)):
            if real:
                return self.store.execute(job['generation_id'], adapter, owner=process_owner())
            with mock.patch.object(producer, '_encode', fixture_encoder):
                return self.store.execute(job['generation_id'], adapter, owner=process_owner())

    def stage(self, job):
        request = job['request']
        item = xtts_intent.stage(self.spool, request['text'], target_chat_id='777', scope='owner',
            caption='note', run_id='sender', health={'ready': True, **request},
            generation_id=job['generation_id'], queue_id='b'*32, voice_options=request)
        self.spool.enqueue(item)
        return item

    def test_selection_receipt_local_only_and_gate_per_turn(self):
        self.assertEqual(self.settings.mutate(**self.bind), self.first)
        self.assertEqual(SpeechStore().state()['voice'], 'ash')
        self.assertEqual(len((self.settings.root / 'events.jsonl').read_text().splitlines()), 1)
        with self.assertRaisesRegex(XttsError, 'voice_conflict'):
            self.settings.mutate(**{**self.bind, 'profile': CodexProfile('coral')})
        with mock.patch('speech_backend.FishTTSClient') as unrelated:
            catalog = mock.Mock()
            catalog.voices.return_value = {'voices': ['ash'], 'selected': 'ash'}
            self.assertEqual(describe(model=MODEL, client=catalog, with_catalog=True)['codex']['selected'], 'ash')
            unrelated.assert_not_called()
            with self.assertRaisesRegex(XttsError, 'model_not_allowed'):
                describe(model='bad', client=catalog, with_catalog=True)
            catalog.voices.assert_called_once_with(MODEL)
        for model in ('gpt-6.1', '', None, 'gpt-6.2-sol-preview'):
            with self.assertRaisesRegex(XttsError, 'model_not_allowed'):
                self.submit(model)
        self.assertNotIn('model_id', selected())
        with self.assertRaisesRegex(XttsError, 'model_not_allowed'):
            self.store.submit('x', run_id='r', call_id='c', selection=selected(), channel={})
        self.settings.mutate(enabled=False, actor='local', request_id='2'*32)
        self.assertIsNone(selected(model=MODEL))
        with self.assertRaisesRegex(XttsError, 'config_changed'):
            self.settings.mutate(enabled=True, actor='local', request_id='4'*32,
                                 provider='codex', checked_voice='another')
        self.settings.mutate(enabled=True, actor='local', request_id='3'*32)
        self.assertEqual(selected(model=MODEL)['profile_id'], self.first['profile_id'])

    def test_author_voice_replay_and_original_destination(self):
        job = self.submit()
        self.assertEqual(self.submit(), job)
        with self.assertRaisesRegex(XttsError, 'generation_conflict'):
            self.submit(MODELS[-1])
        item = self.stage(job)
        request = read_intent(item.path)
        self.assertEqual(request['author_model'], MODEL)
        verify_request(request, job)
        with self.assertRaisesRegex(XttsError, 'generation_authority_mismatch'):
            verify_request({**request, 'author_model': MODELS[-1]}, job)
        self.assertEqual(xtts_intent.existing_generation_delivery(self.spool, job, 'note', item.queue_id)['run_id'], 'sender')
        self.settings.mutate(provider='codex', profile=CodexProfile('coral'), request_id='a'*32, actor='other')
        relay = mock.Mock(side_effect=lambda _: stream_response(AUDIO, DONE))
        ready = self.execute(job, relay)
        self.assertEqual(ready['state'], 'ready', ready)
        self.assertEqual(self.store.observation(ready)['audio']['voice'], 'ash')
        self.assertEqual(json.loads(relay.call_args.args[0].content),
                         {'model': MODEL, 'voice': 'ash', 'text': job['request']['text']})
        self.assertEqual(self.execute(job, relay), ready)
        relay.assert_called_once()
        xtts_intent.prepare_generation(self.spool, item, self.store)
        self.assertEqual(xtts_intent.prepared(self.spool, item).sha256, ready['result']['sha256'])

    def test_partial_audio_or_cancel_cannot_be_retried_or_published(self):
        for case in ('eof', 'cancel', 'busy'):
            job = self.submit(call=case)
            identity = job['generation_id']
            def handler(request):
                if case == 'cancel':
                    self.store.cancel(identity)
                    raise VoiceError('bridge_busy')
                if case == 'busy':
                    return stream_response(b'{"type":"error","error":"bridge_busy"}\n')
                return stream_response(AUDIO)
            relay = mock.Mock(side_effect=handler)
            result = self.execute(job, relay)
            self.assertEqual(result['state'], 'failed' if case == 'busy' else 'unknown', result)
            if case == 'cancel': self.assertEqual(result['error'], 'remote_cancel_unconfirmed')
            self.assertFalse(self.store.audio_path(identity).exists())
            self.assertEqual(self.execute(job, relay), result)
            relay.assert_called_once()
            with self.assertRaisesRegex(XttsError, 'generation_' + result['state']):
                asyncio.run(upload(mock.AsyncMock(), self.store, {**job['request'], 'generation_id': identity}))

    def test_native_cancel_racing_commit_or_worker_loss_never_reports_remote_stop(self):
        for case in ('commit', 'lost'):
            identity = self.submit(call=case)['generation_id']
            self.store.update(identity, 'running', owner={}, attempt_id='f'*32)
            self.assertEqual(self.store.cancel(identity)['state'], 'cancel_requested')
            if case == 'commit':
                result = self.store.complete(identity, {}, attempt='f'*32)
            else:
                result, = self.store.recover_lost()
            self.assertEqual((result['state'], result['error']), ('unknown', 'remote_cancel_unconfirmed'))
            self.assertNotIn('audio', self.store.observation(result))
            self.assertEqual(self.store.cancel(identity), result)
            relay = mock.Mock()
            self.assertEqual(self.store.execute(identity, relay, owner=process_owner()), result)
            relay.stream_intent.assert_not_called()

    def test_changed_bytes_after_preupload_rejected(self):
        job = self.submit()
        item = self.stage(job)
        ready = self.execute(job, lambda _: stream_response(AUDIO, DONE))
        path = self.store.audio_path(job['generation_id'])
        path.write_bytes(path.read_bytes().replace(b'fixture', b'changed'))
        with self.assertRaisesRegex(XttsError, 'generation_integrity'):
            xtts_intent.prepare_generation(self.spool, item, self.store,
                upload_receipt={'attempt_id': ready['attempt_id'], 'sha256': ready['result']['sha256']})
        self.assertIsNone(xtts_intent.prepared(self.spool, item))

    def scan_old_speech(self, raw, rpc, *, archive_error=None, allowed=True, denied=None):
        job = self.submit()
        identity = job['generation_id']
        self.store.update(identity, 'running', attempt_id='f'*32)
        self.store.audio_path(identity).write_bytes(raw)
        self.store.complete(identity, {**job['request'], 'voice': 'ash', 'bytes': len(raw),
                                      'sha256': hashlib.sha256(raw).hexdigest()})
        item = self.stage(job)
        os.utime(item.path, (1, 1))
        from test_direct_telegram_outbox import runner

        replace = os.replace
        def guarded(src, dst, *args, **kwargs):
            if denied is not None and Path(dst) == self.spool._record_path(item.queue_id) and len(denied) < 3:
                denied.append(dst)
                raise PermissionError('replace denied')
            return replace(src, dst, *args, **kwargs)

        async def scan():
            for _ in range(3 if denied is not None else 2):
                held = set()
                for pending in self.spool.pending():
                    await runner._attempt_queued_media(777, pending, ctx=None, held_queue_ids=held)
                    task = runner._SPEECH_PREPARING.get(pending.queue_id)
                    if task:
                        await task
                self.spool.cleanup(held_queue_ids=held)

        with (mock.patch('media.os.replace', guarded),
              mock.patch.object(runner, '_media_spool', return_value=self.spool),
              mock.patch('xtts_generations.Generations', return_value=self.store),
              mock.patch.object(runner.agent, 'run_speech_preparation_allowed', return_value=allowed),
              mock.patch.object(runner.agent, 'run_speech_prepared', side_effect=archive_error),
              mock.patch.object(runner, '_send_turn_media') as send,
              mock.patch.object(runner, 'client', rpc)):
            asyncio.run(scan())
            send.assert_not_awaited()
        return item

    def test_ready_audio_above_spool_cap_fails_before_first_part(self):
        self.spool.audio_max_bytes = 1024 * 1024
        rpc = mock.AsyncMock(return_value=True)
        self.scan_old_speech(ogg_fixture().ljust(2 * 1024 * 1024, b'x'), rpc)
        rpc.assert_not_awaited()
        self.assertFalse(self.spool.pending())
        failed, = self.spool.outbox_results('failed')
        self.assertEqual(failed['result']['reason'], 'Speech preparation: oversized_audio')

    def test_attachment_and_failure_writes_denied_retry_only_the_receipt(self):
        denied = []
        rpc = mock.AsyncMock(return_value=True)
        self.scan_old_speech(ogg_fixture(), rpc, denied=denied)
        self.assertEqual(len(denied), 3)  # attachment, failure, second scan
        rpc.assert_awaited_once()
        self.assertFalse(self.spool.pending())
        failed, = self.spool.outbox_results('failed')
        self.assertEqual(failed['result']['reason'], 'Speech preparation: PermissionError')

    def test_part_rpc_exception_is_terminal_without_recording_private_detail(self):
        rpc = mock.AsyncMock(side_effect=RuntimeError('private RPC detail'))
        self.scan_old_speech(ogg_fixture(), rpc)
        rpc.assert_awaited_once()
        self.assertFalse(self.spool.pending())
        failed, = self.spool.outbox_results('failed')
        self.assertEqual(failed['result']['reason'], 'Speech preparation: RuntimeError')

    def test_persistent_part_disconnect_is_bounded(self):
        rpc = mock.AsyncMock(side_effect=ConnectionError('private RPC detail'))
        self.scan_old_speech(ogg_fixture(), rpc)
        self.assertEqual(rpc.await_count, 2)
        self.assertFalse(self.spool.pending())
        failed, = self.spool.outbox_results('failed')
        self.assertEqual(failed['result']['reason'], 'Speech preparation: ConnectionError')

    def test_post_commit_archive_error_keeps_prepared_delivery(self):
        rpc = mock.AsyncMock(return_value=True)
        item = self.scan_old_speech(ogg_fixture(), rpc, archive_error=OSError('archive unavailable'))
        rpc.assert_awaited_once()
        self.assertEqual(self.spool.pending(), (item,))
        self.assertEqual(xtts_intent.prepared(self.spool, item).path.read_bytes(), ogg_fixture())

    def test_explicit_pause_still_holds_over_age_speech(self):
        rpc = mock.AsyncMock()
        item = self.scan_old_speech(ogg_fixture(), rpc, allowed=False)
        rpc.assert_not_awaited()
        self.assertEqual(self.spool.pending(), (item,))

    def test_explicit_stream_restart_still_defers_over_age_speech(self):
        rpc = mock.AsyncMock(side_effect=XttsError('stream_restart'))
        item = self.scan_old_speech(ogg_fixture(), rpc)
        self.assertEqual(self.spool.pending(), (item,))
        record = self.spool._read_record_locked(self.spool._record_path(item.queue_id))
        self.assertGreater(record['preparation_retry_at'], record['created_at'])

    def test_corrupt_profile_or_existing_artifact_never_posts(self):
        job = self.submit()
        path = self.store.audio_path(job['generation_id'])
        path.write_bytes(b'previous')
        relay = mock.Mock()
        self.assertEqual(self.execute(job, relay)['error'], 'generation_conflict')
        self.assertEqual(path.read_bytes(), b'previous')
        second = self.submit(call='second')
        profile = self.settings.root / 'codex_profiles' / (self.first['profile_id'] + '.json')
        profile.write_text('{"voice":"coral"}')
        self.assertEqual(self.execute(second, relay)['error'], 'profile_changed')
        relay.assert_not_called()

    @unittest.skipUnless(os.name == 'posix' and shutil.which('ffmpeg'), 'Linux codec acceptance')
    def test_real_opus_and_telegram_upload_without_sending(self):
        from telethon.tl import types
        job = self.submit()
        item = self.stage(job)
        frame = json.dumps({'type': 'audio', 'pcm': base64.b64encode(bytes(48000)).decode()}).encode()+b'\n'
        result = self.execute(job, lambda _: stream_response(frame, DONE), real=True)
        self.assertEqual(result['state'], 'ready', result)
        self.assertAlmostEqual(result['result']['audio_seconds'], 1.0, places=3)
        rpc = mock.AsyncMock(return_value=True)
        receipt = {}
        media = asyncio.run(upload(rpc, self.store, read_intent(item.path), receipt=receipt, part_size=1024))
        self.assertTrue(any(isinstance(a, types.DocumentAttributeAudio) and a.voice for a in media.attributes))
        self.assertEqual(receipt['sha256'], result['result']['sha256'])
        xtts_intent.prepare_generation(self.spool, item, self.store, upload_receipt=receipt)
        self.assertEqual(b''.join(c.args[0].bytes for c in rpc.await_args_list),
                         xtts_intent.prepared(self.spool, item).path.read_bytes())
