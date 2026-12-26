"""Synthetic, offline tests of the Praxis video client. Never uses a real subscription."""
import base64
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock

import httpx
import openai

import llm
import speech_input
import video_adaptive as adaptive
from video_frames import Clip, valid_window
import video_read as video


def window(start=.5, end=1.125, fps=24, **extra):
    return dict(video_id="clip", start_seconds=start, end_seconds=end, fps=fps, width=320) | extra


def tool(key, args=None, name="video_read"):
    data = window() if args is None else args
    return dict(id=key, type="function", function=dict(
        name=name, arguments=data if isinstance(data, str) else json.dumps(data)))


def event(text=None, calls=(), finish=None, **extra):
    delta = dict(role="assistant", content=text)
    if calls:
        delta["tool_calls"] = [dict(call, index=i) for i, call in enumerate(calls)]
    return dict(id="c", object="chat.completion.chunk", created=1, model="test",
                choices=[dict(index=0, delta=delta, finish_reason=finish)], **extra)


def request(*items):
    return [event(calls=items, finish="tool_calls")]


def answer():
    return [event("ok", finish="stop", usage=dict(
        prompt_tokens=11, completion_tokens=3, total_tokens=14, prompt_tokens_details=dict(cached_tokens=4)))]


class Adaptive(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.replies = []
        self.client = openai.OpenAI(base_url="http://host.docker.internal:5012/v1", api_key="fixture")
        self.addCleanup(self.client.close)
        self.prefs = {"video_audio": True}
        self.clip = Mock(duration=2., size=(320, 180), average=24.)
        self.clip.bounds.side_effect = lambda a, duration: (a, 2. if duration is None else a + duration)
        self.clip.overview.return_value = [(0., "abc")]
        self.clip.detail.return_value = [(.5, "def")]
        self.clip.pcm.return_value = bytes(16000)
        self.enterContext(patch.object(Clip, "open", return_value=self.clip))
        self.enterContext(patch.object(speech_input, "effective", return_value=self.prefs))
        self.enterContext(patch.object(llm, "_client_for", return_value=self.client))
        self.count = self.enterContext(patch.object(llm, "_usage_add"))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", self.respond))

    def respond(self, req):
        self.assertEqual(str(req.url), "http://host.docker.internal:5012/v1/chat/completions")
        self.sent.append(json.loads(req.content))
        events = self.replies.pop(0)
        data = "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data.encode())

    def run_clip(self, **kwargs):
        return video.analyze("private-clip.mp4", "What happened?", **kwargs)

    def test_two_reads_replace_only_detail_and_retain_call_history(self):
        self.replies = [request(tool("a")), request(tool("b", window(.75, 1, 8))), answer()]
        self.clip.detail.side_effect = [[(.5, "first")], [(.75, "second")]]
        result = self.run_clip(audio=True, model="vision")
        self.assertEqual([r["timestamps_seconds"] for r in result["reads"]], [[.5], [.75]])
        self.assertEqual(result["answer"], "ok")
        self.assertEqual(result["usage"][:2], [None, None])
        self.assertEqual(result["usage"][2]["cache_read"], 4)
        self.assertEqual(self.count.call_count, 1)
        for i, body in enumerate(self.sent):
            self.assertEqual(body["model"], "vision")
            self.assertTrue(body["stream"])
            self.assertEqual(body["tools"], [adaptive.TOOL])
            self.assertNotIn("private-clip", json.dumps(body))
            msgs = body["messages"]
            self.assertEqual([m["tool_call_id"] for m in msgs if m["role"] == "tool"], ["a", "b"][:i])
            parts = [p for m in msgs if m["role"] == "user" for p in m["content"]]
            self.assertEqual(sum(p["type"] == "input_audio" for p in parts), 1)
            self.assertEqual(sum(p["type"] == "image_url" for p in parts), 1 + int(i > 0))
        self.assertNotIn("base64,first", json.dumps(self.sent[-1]))
        self.assertIn("base64,second", json.dumps(self.sent[-1]))

    def test_overview_only_and_audio_preferences(self):
        for enabled, options in [(True, {}), (False, {"audio": True}), (True, {"audio": True, "mute": True})]:
            self.prefs["video_audio"] = enabled
            self.replies = [answer()]
            out = self.run_clip(**options)
            self.assertEqual(out["reads"], [])
            self.assertFalse(out["video"]["audio_included"])
        self.clip.pcm.assert_not_called()

    def test_bad_and_empty_windows_can_recover_without_exceeding_selection(self):
        self.replies = [request(tool("a", window(0, .1))), request(tool("b", window(.51, .56))),
                        request(tool("c"), tool("d")), answer()]
        self.clip.detail.side_effect = [[], [(.5, "fine")]]
        result = self.run_clip(start=.5, seconds=1)
        self.assertEqual(self.clip.detail.call_count, 2)
        self.assertEqual(len(result["reads"]), 1)
        receipts = [json.loads(m["content"]) for m in self.sent[-1]["messages"] if m["role"] == "tool"]
        self.assertEqual(["error" in r for r in receipts], [True, True, False, True])

    def test_no_extra_decode_on_fifth_request(self):
        self.replies = [request(tool(str(i))) for i in range(5)]
        with self.assertRaisesRegex(RuntimeError, "5"):
            self.run_clip()
        self.assertEqual(len(self.sent), 5)
        self.assertEqual(self.clip.detail.call_count, 4)

    def test_invalid_calls_or_unconfirmed_finishes_never_decode(self):
        bad = [request(tool("x", name="other")), request(tool("x", window(path="other"))),
               request(tool("")), request(tool("x"), tool("x")), request(tool("a", "{")),
               request(tool("z", '{"a":1,"a":2}')), [event(calls=[tool("t")], finish="stop")],
               [event(calls=[tool("t")], finish="length")], [event(calls=[tool("t")])],
               [event(finish="tool_calls")], [event("partial", finish="error")],
               [event("partial", finish="stop"), event("tail")],
               [event("partial", finish="stop", relay_terminal={"code": "subscription_window_exhausted"})]]
        for events in bad:
            with self.subTest(events=events), self.assertRaises((RuntimeError, ValueError)):
                self.replies = [events]
                self.run_clip()
        self.clip.detail.assert_not_called()
        self.assertEqual(len(self.sent), len(bad))

    def test_repeated_id_across_rounds_is_rejected(self):
        self.replies = [request(tool("x")), request(tool("x"))]
        with self.assertRaises(ValueError):
            self.run_clip()
        self.clip.detail.assert_called_once()

    def test_a_split_call_waits_for_its_own_final_and_usage_trailer(self):
        first = tool("x")
        arguments = first["function"]["arguments"]
        first["function"]["arguments"] = arguments[:11]
        continuation = {"function": {"arguments": arguments[11:]}}
        trailer = answer()[0]
        trailer["choices"] = []
        self.replies = [[event(calls=[first]), event(calls=[continuation]),
                         event(finish="tool_calls"), trailer], answer()]
        result = self.run_clip()
        self.assertEqual(result["usage"][0]["cache_read"], 4)
        self.clip.detail.assert_called_once_with(window())
        self.assertEqual(self.sent[1]["messages"][2]["tool_calls"], [tool("x")])

    def test_mismatched_choice_or_terminal_cannot_authorize_decode(self):
        foreign = event(finish="tool_calls")
        foreign["choices"][0]["index"] = 1
        for final in [foreign, event(finish="tool_calls", relay_terminal={"code": "upstream_torn"}),
                      event(finish="tool_calls", relay_terminal={"code": "unknown"})]:
            with self.subTest(final=final):
                self.replies = [[event(calls=[tool("x")]), final], answer()]
                with self.assertRaises((ValueError, RuntimeError)):
                    self.run_clip()
        self.clip.detail.assert_not_called()

    def test_explicit_sound_requires_both_approval_and_a_usable_track(self):
        self.prefs["video_audio"] = True
        self.clip.pcm.side_effect = ValueError("unavailable")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.run_clip(audio=True)
        self.assertEqual(self.sent, [])

    def test_no_implicit_remote_or_oversized_follow_up(self):
        self.replies = [request(tool("x")), answer()]
        self.clip.detail.return_value = [(.5, "x" * 12000)]
        with patch.object(video, "MAX_REQUEST_BYTES", 6000), self.assertRaisesRegex(ValueError, "32 МиБ"):
            self.run_clip()
        self.assertEqual(len(self.sent), 1)
        with patch.object(llm, "_client_for", return_value=Mock(base_url="https://example.org/v1")), \
                self.assertRaisesRegex(RuntimeError, "локальное"):
            self.run_clip()
        self.assertEqual(len(self.sent), 1)


class Windows(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_overview_keeps_one_frame_flash_at_exact_quarter(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "flash.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:size=160x96:rate=10:duration=3.2", "-vf",
                            "drawbox=x=20:y=12:w=120:h=72:color=lime:t=fill:enable='eq(n,24)'",
                            "-c:v", "mpeg4", "-threads", "1", str(f)], check=True, timeout=30)
            clip = Clip.open(f)
            frames = clip.overview(0, clip.duration)
            self.assertEqual([t for t, _ in frames], [0., .8, 1.6, 2.4])
            # Check the decoded image as well as the timestamp.
            pixel = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "crop=8:8,scale=1:1",
                 "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo", "pipe:1"],
                input=base64.b64decode(frames[-1][1]), capture_output=True, check=True, timeout=15)
            r, g, b = pixel.stdout
            self.assertTrue(g > 220 and max(r, b) < 30, (r, g, b))

    def test_overview_rounds_each_target_once_inside_half_open_window(self):
        clip = Clip(Path("unused"), 3., (160, 96), 10., 10.)
        with patch.object(Clip, "_sample", side_effect=lambda t, *a, **kw: [(t, "image")]):
            # Rounding both endpoints before interpolation shifts the inner points.
            frames = clip.overview(1.0000001, 1.0000101)
            self.assertEqual([t for t, _ in frames], [1.000001, 1.000003, 1.000006, 1.000008])
            self.assertEqual(clip.overview(1., 1.000001), [(1., "image")])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_seek_between_mpeg_ts_keyframes_returns_the_actual_window(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "fixture.ts"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x120:rate=25:duration=4",
                            "-c:v", "mpeg2video", "-g", "25", "-threads", "1", str(f)],
                           check=True, timeout=30)
            clip = Clip.open(f)
            sample = clip.detail(window(2.52, 2.72, 25))
            self.assertEqual([t for t, _ in sample], [2.52, 2.56, 2.6, 2.64, 2.68])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_late_pcm_keeps_short_silence_and_sample_bounds(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "late.mkv"
            tone = b"\x01\x20" * 16000
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x120:rate=25:duration=2", "-f", "s16le",
                            "-ar", "16000", "-ac", "1", "-i", "pipe:0", "-af", "asetpts=PTS+1/TB",
                            "-c:v", "mpeg4", "-c:a", "pcm_s16le", "-threads", "1", str(f)],
                           input=tone, check=True, timeout=30)
            clip = Clip.open(f)
            self.assertEqual(clip.pcm(.999, 1.25), bytes(32) + tone[:8000])
            self.assertEqual(clip.pcm(1.0000625, 1.25), tone[2:8000])

    def test_window_grid(self):
        for w in [window(8.3, 128.3, .1), window(0, 16/24, 24), window(0, .1, 120, width=1280)]:
            self.assertTrue(valid_window(w, 0, 200))
        for w in [window(8.3, 128.300001, .1), window(0, .8, 24), window(fps=121),
                  window(fps=True), window(width=320.), window(width=1281), window(start=float("nan")),
                  window(fps=.001), window(video_id="other"), window(start=-1), window(0, 1e-9, 1)]:
            self.assertFalse(valid_window(w, 0, 200))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_real_grid_and_samples(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "fixture.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=320x192:rate=25:duration=2", "-f", "lavfi", "-i",
                            "sine=frequency=660:duration=2", "-c:v", "mpeg4", "-threads", "1",
                            "-c:a", "aac", str(f)], check=True, timeout=30)
            clip = Clip.open(f)
            self.assertEqual(clip.duration, 2)
            self.assertEqual([t for t, _ in clip.overview(.4, 1.2)], [.4, .6, .8, 1.])
            sample = clip.detail(window(.12, .28, 24))
            self.assertEqual([t for t, _ in sample], [.12, .2, .24])
            self.assertEqual(len({jpeg for _, jpeg in sample}), len(sample))
            self.assertTrue(all(base64.b64decode(jpeg).startswith(b"\xff\xd8") for _, jpeg in sample))
            self.assertEqual(clip.detail(window(.121, .14, 25)), [])
            self.assertFalse(clip.detail(window(.1200002, .16, 25)))
            self.assertTrue(valid_window(window(.6, .8, 20), *clip.bounds(.1, .7)))
            self.assertTrue(15600 <= len(clip.pcm(.5, 1.)) <= 16000)
            with self.assertRaises(ValueError):
                clip.pcm(0, 600.001)
