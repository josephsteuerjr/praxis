"""Public clip hand, real PyAV timestamps and a scripted, offline relay."""
import base64
from fractions import Fraction
import io
import json
import unittest
from unittest.mock import Mock, patch
import wave

import test_video_coverage_2612 as fixtures
import video_adaptive
import video_read


def call(key, start, end):
    args = dict(video_id='clip', start_seconds=start, end_seconds=end, fps=4, width=128)
    return {'id':key,'type':'function','function':{'name':'video_read','arguments':json.dumps(args)}}


class VideoLimits(unittest.TestCase):
    setUp = fixtures.ClipReport.setUp
    choose = fixtures.ClipReport.choose
    report = fixtures.ClipReport.report

    def test_ineligible_empty_and_excess_windows_are_not_silently_reported_as_overview(self):
        fixtures.sample(self.path, False)
        turns = [('', [call('a', 0, 3), call('b', .01, .1)], None),
                 ('', [call('c', .2500002, .7500002), call('d', 0, 1)], None),
                 (fixtures.RAW, [], None)]
        with patch.object(video_adaptive, '_turn', side_effect=turns):
            _, _, record = self.report(adaptive=True)
        self.assertEqual(record['mode'], 'detail')
        self.assertEqual(len(record['reads']), 1)
        self.assertEqual(record['reads'][0]['timestamps_seconds'], [.5, .75])
        self.assertEqual(record['rejected_windows'], [
            {'turn':1, 'index':0, 'reason':'invalid_window'},
            {'turn':1, 'index':1, 'reason':'empty_interval'},
            {'turn':2, 'index':1, 'reason':'one_window_per_turn'}])

    def test_no_successful_detail_and_one_rejected_window_is_distinct_from_no_requests(self):
        fixtures.sample(self.path, False)
        with patch.object(video_adaptive, '_turn', side_effect=[('', [call('a', 0, 3)], None), (fixtures.RAW, [], None)]):
            _, _, record = self.report(adaptive=True)
        self.assertEqual(record['mode'], 'overview')
        self.assertEqual(record['reads'], [])
        self.assertEqual(record['rejected_windows'], [{'turn':1, 'index':0, 'reason':'invalid_window'}])

    def test_fractional_start_never_exports_a_preceding_frame_or_partial_audio_sample(self):
        fixtures.sample(self.path, True)
        for adaptive in (True, False):
            with patch.object(video_adaptive, '_turn', return_value=(fixtures.RAW, [], None)) as turn, \
                    patch.object(video_read, '_ask', return_value=fixtures.RAW) as ask:
                _, _, record = self.report(adaptive=adaptive, start=.2500002, seconds=.5)
            video = record['video']
            self.assertEqual(video['overview_seconds' if adaptive else 'timestamps_seconds'], [.5,.75])
            parts = turn.call_args.args[2][1]['content'] if adaptive else ask.call_args.args[0]
            track, = [part['input_audio']['data'] for part in parts if part['type']=='input_audio']
            with wave.open(io.BytesIO(base64.b64decode(track))) as wav:
                self.assertEqual(wav.getnframes(), 7999)

    def test_exact_fractional_sum_never_rejects_the_last_detail_request(self):
        fixtures.sample(self.path, False)
        with patch.object(video_adaptive, '_turn', side_effect=[('', [call('a', .25, .8)], None), (fixtures.RAW, [], None)]):
            _, _, record = self.report(adaptive=True, start=.1, seconds=.7)
        self.assertEqual(record['video']['end_seconds'], .8)
        self.assertEqual(record['reads'][0]['timestamps_seconds'], [.25,.5,.75])

    def test_manual_sample_does_not_fill_a_gap_from_later_frames(self):
        import av
        with av.open(str(self.path), mode='w', format='matroska') as out:
            stream = out.add_stream('ffv1', rate=8)
            stream.width, stream.height, stream.pix_fmt = 80, 64, 'yuv420p'
            for n in (0, 4, 5, 6, 7):
                frame = av.VideoFrame(80, 64, 'yuv420p')
                frame.pts, frame.time_base = n, Fraction(1, 8)
                for plane in frame.planes:
                    plane.update(bytes([16 + 20*n]) * plane.buffer_size)
                out.mux(stream.encode(frame))
            out.mux(stream.encode(None))
        with patch.object(video_read, '_ask', return_value=fixtures.RAW):
            _, _, record = self.report(frames=4, seconds=1)
        self.assertEqual(record['video']['timestamps_seconds'], [0, .5, .75])

    def test_report_precision_does_not_hide_the_frame_at_one_third(self):
        import av
        # Matroska normally rounds the source clock to milliseconds. Retain
        # the original 30 Hz clock here, as in a movie with exact PTS.
        frames = []
        for n in (0, 10, 11, 20):
            frame = av.VideoFrame(80, 64, 'yuv420p')
            frame.pts, frame.time_base = n, Fraction(1, 30)
            for plane in frame.planes:
                plane.update(bytes([16 + n]) * plane.buffer_size)
            frames.append(frame)
        stream = Mock(average_rate=30, base_rate=30, time_base=Fraction(1, 30))
        container = Mock()
        container.decode.return_value = frames
        result = video_adaptive._sample(container, stream, 0, 0, 1, 3, 80)
        self.assertEqual([stamp for stamp, _ in result], [0, .333333, .666667])
