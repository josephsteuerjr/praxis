"""Edition admission and actual PyAV limits, not the Praxis speech settings service."""
import base64
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
import wave

import llm
from localharness import speech_input, voice_admission
from test_video_coverage_2612 import sample
import video_read as video


class SpeechInputTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'speech.wav'

    def wav(self, samples):
        with wave.open(str(self.path), 'wb') as audio:
            audio.setparams((1, 2, 16000, 0, 'NONE', 'NONE'))
            audio.writeframes(bytes(samples * 2))
        return self.path

    def recognize(self, local, owner=True, **settings):
        return speech_input.recognize(self.path, local, settings={'enabled': True, **settings},
                                      owner_dm=owner, unavailable=lambda enabled: 'unavailable',
                                      signature='fixture')

    def test_routing(self):
        for mode, owner, native in [('whisper', True, False), ('auto', False, False),
                                    ('auto', True, True), ('astra', False, True)]:
            self.path = self.root / f'{mode}-{owner}.wav'
            self.wav(1600)
            local = Mock(return_value='local')
            with self.subTest(mode=mode, owner=owner), patch.object(video, '_ask', return_value='native') as ask:
                self.assertIn('native' if native else 'local', self.recognize(local, owner, recognition=mode))
                self.assertEqual((ask.call_count, local.call_count), (int(native), int(not native)))
                self.assertEqual(voice_admission.state(self.path)['provider'], 'astra' if native else 'whisper')

    def test_disabled_never_forwards(self):
        self.wav(1600)
        local = Mock()
        with patch.object(video, '_ask') as ask:
            self.assertEqual(self.recognize(local, enabled=False, recognition='astra'), 'unavailable')
            local.assert_not_called()
            ask.assert_not_called()

    def test_fallback_once(self):
        self.wav(1600)
        original = self.path.read_bytes()
        local = Mock(side_effect=[RuntimeError('offline'), 'local transcript'])
        with patch.object(video, '_ask', side_effect=TimeoutError) as ask:
            self.assertEqual(self.recognize(local, recognition='astra'), 'unavailable')
            voice_admission.retry(self.path)
            for _ in range(2):
                self.assertIn('local transcript', self.recognize(local, recognition='astra'))
            ask.assert_called_once()
            self.assertEqual([c.args for c in local.call_args_list], [(self.path,)] * 2)
            self.assertEqual(self.path.read_bytes(), original)

    def test_reject_long_or_playlist(self):
        self.path.write_bytes(b'#EXTM3U\nfile:///not-an-attachment')
        with patch('av.open') as decoder, self.assertRaisesRegex(ValueError, 'unsupported_media'):
            video.short_audio(self.path)
        decoder.assert_not_called()
        self.wav(30 * 16000 + 1)
        with patch.object(video, '_ask') as ask:
            self.assertIn('local', self.recognize(Mock(return_value='local'), recognition='astra'))
            ask.assert_not_called()

    def test_real_ten_minute_wav_and_next_sample(self):
        for seconds, allow_long, reason in [(30, False, 'long_audio_not_enabled'), (600, True, 'audio_too_long')]:
            with self.subTest(seconds=seconds):
                count = seconds * 16000
                part = video.short_audio(self.wav(count), allow_long=allow_long)
                with wave.open(io.BytesIO(base64.b64decode(part['input_audio']['data']))) as audio:
                    self.assertEqual(audio.getnframes(), count)
                with self.assertRaisesRegex(ValueError, reason):
                    video.short_audio(self.wav(count + 1), allow_long=allow_long)

    def test_long_read_timeout_without_retries(self):
        self.wav(30 * 16000 + 1)
        response = SimpleNamespace(text='готово', stop_reason='end_turn', usage={})
        cfg = {'image_channel': dict(base_url='http://127.0.0.1:5011', api_key='fixture')}
        local = Mock()
        with patch.object(llm, '_config', return_value=cfg), patch('openai.OpenAI') as client, \
                patch.object(llm, '_openai_from_stream', return_value=response), patch.object(llm, '_usage_add') as count:
            self.assertIn('готово', self.recognize(local, recognition='astra', long_audio=True))
            local.assert_not_called()
            count.assert_called_once_with('evaluator', {}, model=video.MODEL, vision=False)
            kw = client.call_args.kwargs
            self.assertEqual(kw['max_retries'], 0)
            self.assertEqual(kw['timeout'], 180)
            self.assertEqual(kw['http_client'].timeout.read, 180)
            self.assertFalse(kw['http_client'].trust_env)
            self.assertTrue(kw['http_client'].is_closed)
            client.return_value.chat.completions.create.assert_called_once()

    def test_video_audio_off_cannot_be_overridden(self):
        clip = self.root / 'media/artifacts/clip.mkv'
        clip.parent.mkdir(parents=True)
        sample(clip, True)
        cfg = {'clip_settings': dict(frames=4, audio=False)}
        with patch.object(llm, 'BASE', self.root), patch.object(llm, '_config', return_value=cfg), \
                patch.object(video, '_ask', return_value='answer') as ask:
            reply = video.read(clip, 'question', mute=False)
        kinds = [part['type'] for part in ask.call_args.args[0]]
        self.assertNotIn('input_audio', kinds)
        self.assertEqual(kinds.count('image_url'), 4)
        report = json.loads(reply.splitlines()[2])['video']
        self.assertTrue(report['audio_available'])
        self.assertFalse(report['audio_included'])
