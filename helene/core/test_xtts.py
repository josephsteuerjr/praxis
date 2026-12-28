"""Offline edition XTTS contracts. No Praxis socket daemon or model weights."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import media_audio
import xtts_tts_client as client
import xtts_tts_worker as worker


class ConditioningTests(unittest.TestCase):
    def test_builtin_fields_are_named_and_cache_is_reused(self):
        engine = SimpleNamespace(speaker_manager=SimpleNamespace(speakers={
            'named': {'speaker_embedding': 'speaker', 'gpt_cond_latent': 'conditioning'},
            'missing': {'speaker_embedding': 'speaker'}}))
        profiles = worker.profiles(engine)
        first = profiles.get({'speaker': 'named'})
        self.assertEqual(first[1], ('conditioning', 'speaker'))
        self.assertEqual(profiles.get({'speaker': 'named'}), first)
        self.assertEqual(profiles.hits, 1)
        with self.assertRaises(ValueError):
            profiles.get({'speaker': 'missing'})
        with self.assertRaises(InterruptedError):
            profiles.get({'speaker': 'named'}, stopped=lambda: True)

    def test_reference_content_change_invalidates_same_path(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'voice.wav'
        path.write_bytes(b'original')
        calls = []

        def condition(audio_path, max_ref_length=10):
            # Replace the original between fingerprinting and model read.
            path.write_bytes(b'updated')
            calls.append(Path(audio_path[0]))
            return calls[-1].read_bytes(), max_ref_length

        profiles = worker.VoiceProfiles(SimpleNamespace(get_conditioning_latents=condition))
        request = {'reference': str(path)}
        first = profiles.get(request)
        second = profiles.get(request)
        self.assertEqual(first[1], (b'original', 10))
        self.assertEqual(second[1], (b'updated', 10))
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(profiles.get(request), second)
        self.assertEqual(len(calls), 2)
        self.assertFalse(any(snapshot.exists() for snapshot in calls))
        request['conditioning'] = {'max_ref_length': 5}
        self.assertEqual(profiles.get(request)[1], (b'updated', 5))

    def test_cancel_after_conditioning_cannot_cache_profile(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'voice.wav'
        path.write_bytes(b'fixture')
        cancelled = False

        def condition(audio_path):
            nonlocal cancelled
            cancelled = True
            return 'c', 's'

        profiles = worker.VoiceProfiles(SimpleNamespace(get_conditioning_latents=condition))
        with self.assertRaises(InterruptedError):
            profiles.get({'reference': str(path)}, stopped=lambda: cancelled)
        self.assertFalse(profiles.cache)

    def test_long_text_keeps_words_and_respects_real_token_limit(self):
        engine = SimpleNamespace(tokenizer=SimpleNamespace(encode=lambda text, **kw: list(text)),
                                 args=SimpleNamespace(gpt_max_text_tokens=60))
        text = 'Привет, мир! ' + 'Оченьдлинноеслово' * 20 + '.\n' + 'Ещё речь. ' * 30
        parts = list(worker.sentences(engine, text, 'ru'))
        self.assertTrue(all(0 < len(part) < 60 for part in parts))
        self.assertEqual(''.join(''.join(parts).split()), ''.join(text.split()))


class EditionClient(unittest.TestCase):
    """The core's explicit XTTS backend uses an inbox, not legacy RPC selection."""
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / 'output'
        self.output.mkdir()
        self.final = self.root / 'delivered'
        self.enterContext(patch.dict(os.environ, HELENE_XTTS_HOME=str(self.root),
                                     HELENE_XTTS_LANGUAGE='fr', HELENE_XTTS_SPEAKER='A',
                                     HELENE_XTTS_REFERENCE=''))
        self.backend = media_audio.MediaAudio(media_audio.AudioConfig.from_env({
            'PRAXIS_TTS_BACKEND': 'xtts', 'PRAXIS_TTS_OUTPUT_DIR': str(self.final)}))
        self.ready = self.root / 'ready.json'

    def test_missing_worker_never_falls_back(self):
        with self.assertRaisesRegex(RuntimeError, 'not ready'):
            self.backend.synthesize('fixture')
        self.assertFalse((self.root / 'inbox').exists())

    def test_worker_reply_is_bound_to_request_and_output(self):
        self.ready.write_text('{}')
        requests = []

        def respond(_delay):
            path, = (self.root / 'inbox').glob('*.json')
            request = json.loads(path.read_text(encoding='utf-8'))
            requests.append(request)
            self.assertEqual(request['request_id'], path.stem)
            wav = self.output / (path.stem + '.wav')
            wav.write_bytes(b'controlled audio')
            (self.output / path.name).write_text(json.dumps({
                'request_id': path.stem, 'ok': True, 'path': str(wav)}))
            path.unlink()

        with patch.object(client.time, 'sleep', side_effect=respond):
            result = self.backend.synthesize('Ma voix.')
        request, = requests
        self.assertEqual((request['text'], request['speaker'], request['language']), ('Ma voix.', 'A', 'fr'))
        self.assertEqual(result, self.final / (request['request_id'] + '.wav'))
        self.assertEqual(result.read_bytes(), b'controlled audio')
        self.assertFalse(list(self.output.iterdir()))

    def test_unrelated_receipt_or_unrelated_path_is_not_audio(self):
        self.ready.write_text('{}')
        unrelated = self.root / 'unrelated.wav'
        unrelated.write_bytes(b'not the result')
        for mismatched_id in (True, False):
            def respond(_delay):
                path, = (self.root / 'inbox').glob('*.json')
                (self.output / path.name).write_text(json.dumps({
                    'request_id': 'other' if mismatched_id else path.stem,
                    'ok': True, 'path': str(unrelated)}))
                path.unlink()
            with self.subTest(mismatched_id=mismatched_id), patch.object(client.time, 'sleep', side_effect=respond), \
                    self.assertRaisesRegex(RuntimeError, 'identity mismatch' if mismatched_id else 'unavailable'):
                self.backend.synthesize('fixture')
            self.assertFalse(self.final.exists())
            self.assertEqual(unrelated.read_bytes(), b'not the result')

    def test_timeout_marks_only_this_request_cancelled(self):
        self.ready.write_text('{}')
        with self.assertRaises(InterruptedError):
            client.synthesize('fixture', self.final, timeout=0)
        request, = (self.root / 'inbox').glob('*.json')
        self.assertTrue(request.with_suffix('.cancel').exists())
        self.assertFalse(self.final.exists())
