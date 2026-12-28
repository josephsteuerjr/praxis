"""Hélène's attachment reader: real PyAV, isolated configuration and no relay traffic."""
import base64
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

import httpx
import llm
from test_video_coverage_2612 import sample
import video_read as video


class Video(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clip = root / 'media/artifacts/clip.mkv'
        self.clip.parent.mkdir(parents=True)
        self.channel = dict(base_url='http://127.0.0.1:5012', api_key='fixture')
        self.enterContext(mock.patch.object(llm, 'BASE', root))
        self.enterContext(mock.patch.object(llm, '_config', return_value={'image_channel': self.channel}))

    def test_require_local_clip_and_bounds(self):
        for opts in (dict(seconds=600.001), dict(seconds=601, mute=True),
                     dict(start=float('nan')), dict(frames=0), dict(frames=13),
                     dict(frames=True), dict(seconds=float('inf')), dict(mute=1)):
            with self.subTest(opts=opts), self.assertRaisesRegex(ValueError, 'invalid_clip_options'):
                video.prepare('missing', 'fixture', **opts)
        with mock.patch('av.open') as decoder:
            with self.assertRaisesRegex(ValueError, 'unsupported_media'):
                video.prepare(__file__, 'fixture')
            other = Path(llm.BASE) / 'not-an-attachment.mkv'
            other.write_bytes(b'fixture')
            with self.assertRaisesRegex(ValueError, 'attachment_required'):
                video.read(other, 'fixture')
            decoder.assert_not_called()

    def test_request_budget_and_wav(self):
        for invalid in (b'', b'x', bytes(19200002)):
            with self.assertRaisesRegex(ValueError, 'bad_pcm'):
                video._sound(invalid)
        with mock.patch.object(video, 'MAX_REQUEST_BYTES', 128):
            video._check_size(httpx.Request('POST', 'http://localhost', content=bytes(128)))
            with self.assertRaisesRegex(ValueError, 'media_request_exceeds_32_mib'):
                video._check_size(httpx.Request('POST', 'http://localhost', content=bytes(129)))

    def test_ten_minutes_with_sound_and_muted(self):
        sample(self.clip, True, seconds=600, rate=1)
        parts = video.prepare(self.clip, 'fixture', seconds=600, frames=6)
        images = [p for p in parts if p['type'] == 'image_url']
        self.assertEqual(len(images), 6)
        self.assertNotEqual(images[0], images[-1])
        self.assertEqual(len(base64.b64decode(parts[-2]['input_audio']['data'])), 19200044)
        self.assertEqual('500.000000 s', parts[-4]['text'])
        muted = video.prepare(self.clip, 'fixture', seconds=600, frames=2, mute=True)
        self.assertFalse(any(p['type'] == 'input_audio' for p in muted))

    def test_no_remote_or_implicit_fallback(self):
        sample(self.clip, False)
        with mock.patch('openai.OpenAI') as client:
            for url in ('https://example.com/v1', 'http://host.docker.internal:5012/v1',
                        'http://127.0.0.1:5012/v1'):
                self.channel['base_url'] = url
                with self.subTest(url=url), self.assertRaisesRegex(RuntimeError, 'local_relay_unavailable'):
                    video.read(self.clip, 'fixture')
            client.assert_not_called()

    def test_client_receives_ordered_parts_and_no_tools(self):
        sample(self.clip, True)
        parts = video.prepare(self.clip, 'summary')
        response = SimpleNamespace(usage={}, stop_reason='end_turn', text='ok')
        with mock.patch('openai.OpenAI') as client, \
                mock.patch.object(llm, '_openai_from_stream', return_value=response), \
                mock.patch.object(llm, '_usage_add') as count:
            self.assertEqual(video.read(self.clip, 'summary').splitlines()[-1], 'ok')
            count.assert_called_once_with('evaluator', {}, model=video.MODEL, vision=True)
            options = client.call_args.kwargs
            self.assertEqual(options['base_url'], 'http://127.0.0.1:5012/v1')
            self.assertEqual(options['max_retries'], 0)
            transport = options['http_client']
            self.assertIn(video._check_size, transport.event_hooks['request'])
            self.assertFalse(transport.follow_redirects)
            self.assertFalse(transport.trust_env)
            self.assertTrue(transport.is_closed)
            create = client.return_value.chat.completions.create
            self.assertEqual(create.call_args.kwargs['messages'][-1]['content'], parts)
            self.assertNotIn('tools', create.call_args.kwargs)
            response.stop_reason = 'max_tokens'
            with self.assertRaisesRegex(RuntimeError, 'media_incomplete'):
                video.read(self.clip, 'summary')
            self.assertEqual(create.call_count, 2)

    def test_real_clip_windows_and_sound(self):
        sample(self.clip, True)
        parts = video.prepare(self.clip, 'fixture', seconds=2, frames=4)
        self.assertEqual([p['type'] for p in parts],
                         ['text'] + ['text', 'image_url'] * 4 + ['input_audio', 'text'])
        with wave.open(io.BytesIO(base64.b64decode(parts[-2]['input_audio']['data']))) as w:
            self.assertEqual((w.getnchannels(), w.getframerate(), w.getsampwidth()), (1, 16000, 2))
            self.assertEqual(w.getnframes(), 32000)
        self.assertNotEqual(parts[2], parts[8])
        for start, expected in [(0, parts[2]), (1.5, parts[8])]:
            muted = video.prepare(self.clip, 'fixture', start=start, seconds=.5, frames=1, mute=True)
            self.assertEqual([p['type'] for p in muted], ['text', 'text', 'image_url', 'text'])
            self.assertEqual(muted[2], expected)
        with self.assertRaises(ValueError):
            video.prepare(self.clip, 'fixture', start=3)
