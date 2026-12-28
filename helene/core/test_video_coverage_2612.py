"""Synthetic Matroska → public Python hand → local parser. No relay or model."""
from contextlib import nullcontext
from fractions import Fraction
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import frame_language
import llm
import video_adaptive
import video_read
from pyhands import praxis_hands as h

RAW = 'Exact {id} — 你好\nДокумент'


def sample(path, audio, *, seconds=2, rate=4):
    import av
    samples = 16000 // rate
    with av.open(str(path), mode='w', format='matroska') as out:
        video = out.add_stream('ffv1', rate=rate)
        video.width, video.height, video.pix_fmt = 80, 64, 'yuv420p'
        if audio:
            track = out.add_stream('pcm_s16le', rate=16000)
            track.layout = 'mono'
        for n in range(seconds * rate):
            frame = av.VideoFrame(80, 64, 'yuv420p')
            frame.pts = n
            frame.time_base = Fraction(1, rate)
            for plane in frame.planes:
                plane.update(bytes([n % 11 * 20 + 16]) * plane.buffer_size)
            out.mux(video.encode(frame))
            if audio:
                sound = av.AudioFrame(format='s16', layout='mono', samples=samples)
                sound.sample_rate = 16000
                sound.pts = n * samples
                sound.time_base = Fraction(1, 16000)
                sound.planes[0].update(bytes(sound.planes[0].buffer_size))
                out.mux(track.encode(sound))
        out.mux(video.encode(None))
        if audio:
            out.mux(track.encode(None))


class ClipReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = root/'helene.json'
        self.enterContext(patch.dict(os.environ, HELENE_CONFIG=str(self.settings),
                                     PRAXIS_HANDS_ROOT=str(Path(__file__).resolve().parent)))
        self.enterContext(patch.object(llm, 'BASE', root))
        self.preferences = {'audio': True, 'frames': 2}
        self.enterContext(patch.object(llm, '_config', return_value={'clip_settings':self.preferences}))
        self.enterContext(patch.object(video_read, '_local_client', return_value=nullcontext(None)))
        self.path = root/'media/artifacts/clip.mkv'
        self.path.parent.mkdir(parents=True)
        self.choose('fr')

    def choose(self, frame):
        self.settings.write_text(json.dumps({'lang': 'zh' if frame != 'zh' else 'en',
                                            'agent': {'frame_language': frame}}), encoding='utf-8')

    def report(self, **options):
        answer = h.video_read(str(self.path), RAW, **options)
        summary, audio, record, raw = answer.split('\n', 3)
        self.assertEqual(raw, RAW)
        self.assertNotIn('base64', record)
        return summary, audio, json.loads(record)

    def test_overview_includes_audio_and_exact_pts_but_no_invented_detail_or_cost(self):
        sample(self.path, True)
        for frame in frame_language.LANGUAGES:
            self.choose(frame)
            def turn(client, model, history):
                self.assertTrue(any(p['type']=='input_audio' for p in history[1]['content']))
                self.choose('en' if frame != 'en' else 'ru')
                return RAW, [], None
            with patch.object(video_adaptive, '_turn', side_effect=turn):
                summary, audio, record = self.report(adaptive=True)
            with frame_language.use(frame):
                self.assertEqual(frame_language.text('media.coverage.overview',start=0,end=2.0,count=4),summary)
                self.assertEqual(frame_language.text('media.coverage.audio'),audio)
            self.assertEqual(record['mode'], 'overview')
            self.assertEqual(record['video']['overview_seconds'], [0,.5,1,1.5])
            self.assertTrue(record['video']['audio_included'])
            self.assertEqual(record['reads'], [])
            self.assertEqual(record['usage'], [None])

    def test_only_returned_detail_frames_count_and_disabled_audio_stays_absent(self):
        sample(self.path, True)
        self.preferences['audio'] = False
        request = dict(video_id='clip', start_seconds=.75, end_seconds=1.5, fps=4, width=128)
        def call(key, **args):
            return {'id':key, 'type':'function', 'function':{'name':'video_read','arguments':json.dumps(args)}}
        calls = [call('bad', **dict(request, end_seconds=3)), call('good', **request)]
        with patch.object(video_adaptive, '_turn', side_effect=[('', calls, None), (RAW, [], {'out': 0})]) as turn:
            summary, audio, record = self.report(start=.5,seconds=1.5,adaptive=True)
        self.assertEqual(record['mode'],'detail')
        self.assertEqual(record['reads'],[{'request':request,'timestamps_seconds':[.75,1,1.25]}])
        self.assertEqual(record['usage'],[None, {'out': 0}])
        self.assertEqual((record['video']['audio_available'],record['video']['audio_included']),(True,False))
        self.assertEqual(audio,frame_language.text('media.coverage.muted'))
        self.assertNotIn('input_audio',json.dumps(turn.call_args.args[2]))

    def test_manual_sample_reports_actual_frames_when_fewer_than_requested(self):
        sample(self.path, False)
        with patch.object(video_read, '_ask', return_value=RAW) as ask:
            summary, audio, record = self.report(start=1.5, frames=8)
        self.assertEqual(record['mode'],'sample')
        self.assertEqual(record['video']['timestamps_seconds'],[1.5,1.75])
        self.assertEqual(record['video']['end_seconds'],2.0)
        self.assertFalse(record['video']['audio_available'])
        self.assertEqual(audio,frame_language.text('media.coverage.silent'))
        self.assertEqual(sum(p['type']=='image_url' for p in ask.call_args.args[0]),2)
        self.assertEqual(ask.call_args.args[0][-1]['text'],RAW)
