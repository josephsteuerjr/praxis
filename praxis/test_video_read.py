"""Synthetic fixtures only, never contacts a provider."""
import base64
import io
import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

import llm
import video_read as video


def synthetic(root):
    path = root / "synthetic.mp4"
    raw = bytearray()
    for freq in (440, 690, 955):
        raw.extend(b"".join(struct.pack("<h", int(14000*math.sin(2*math.pi*freq*i/16000)))
                            for i in range(9600)))
        raw.extend(bytes(6400))
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=320x240:r=10:d=1.2",
                    "-f", "lavfi", "-i", "color=red:s=320x240:r=10:d=1.2",
                    "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", "pipe:0",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                    "-map", "[v]", "-map", "2:a", "-c:v", "mpeg4", "-threads", "1", "-c:a", "aac",
                    str(path)], input=raw, check=True, timeout=15)
    return path


class Video(unittest.TestCase):
    def test_require_local_clip_and_bounds(self):
        for opts in (dict(seconds=600.001), dict(seconds=601, mute=True),
                     dict(start=float("nan")), dict(frames=0), dict(frames=13),
                     dict(frames=True), dict(seconds=float("inf")), dict(mute=1)):
            with self.assertRaises(ValueError):
                video.prepare("missing", "fixture", **opts)
        with self.assertRaises(ValueError), mock.patch.object(video, "_run") as run:
            video.prepare(__file__, "fixture")
        run.assert_not_called()

    def test_request_budget_and_wav(self):
        import httpx
        with self.assertRaises(ValueError):
            video._sound(bytes(19200002))
        with mock.patch.object(video, "MAX_REQUEST_BYTES", 128):
            video._check_request_size(httpx.Request("POST", "http://localhost", content=bytes(128)))
            with self.assertRaisesRegex(ValueError, "32 МиБ"):
                video._check_request_size(httpx.Request("POST", "http://localhost", content=bytes(129)))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_ten_minutes_with_sound_and_muted(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "ten.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=s=160x90:r=1:d=600", "-f", "lavfi", "-i",
                            "anullsrc=r=16000:cl=mono", "-t", "600", "-c:v", "mpeg4",
                            "-threads", "1", "-c:a", "alac", str(clip)], check=True, timeout=30)
            parts = video.prepare(clip, "fixture", seconds=600, frames=6)
            images = [p for p in parts if p["type"] == "image_url"]
            self.assertEqual(len(images), 6)
            self.assertNotEqual(images[0], images[-1])
            self.assertEqual(len(base64.b64decode(parts[-2]["input_audio"]["data"])), 19200044)
            self.assertIn("500.000", parts[-4]["text"])
            muted = video.prepare(clip, "fixture", seconds=600, frames=2, mute=True)
            self.assertFalse(any(p["type"] == "input_audio" for p in muted))

    def test_no_remote_or_implicit_fallback(self):
        client = mock.Mock(base_url="https://example.com/v1")
        with mock.patch.object(video, "prepare", return_value=[]), \
                mock.patch.object(llm, "_client_for", return_value=client), self.assertRaises(RuntimeError):
            video.read("fixture", "fixture")
        client.with_options.assert_not_called()

    def test_client_receives_ordered_parts_and_no_tools(self):
        client = mock.MagicMock()
        client.base_url = "http://host.docker.internal:5012/v1"
        create = client.with_options.return_value.chat.completions.create
        parts = [{"type":"text","text":"fixture"}]
        resp = SimpleNamespace(usage={},stop_reason="end_turn",text="ok")
        with mock.patch.object(video,"prepare",return_value=parts), \
                mock.patch.object(llm,"_client_for",return_value=client), \
                mock.patch.object(llm,"_openai_from_stream",return_value=resp), \
                mock.patch.object(llm,"_usage_add") as count:
            self.assertEqual(video.read("p","summary"), "ok")
            count.assert_called_once()
            transport = client.with_options.call_args.kwargs["http_client"]
            self.assertFalse(transport.follow_redirects)
            self.assertFalse(transport.trust_env)
            self.assertTrue(transport.is_closed)
            self.assertEqual(create.call_args.kwargs["messages"][-1]["content"],parts)
            self.assertNotIn("tools",create.call_args.kwargs)
            resp.stop_reason = "max_tokens"
            with self.assertRaises(RuntimeError):
                video.read("p","summary")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_real_clip_windows_and_sound(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = synthetic(Path(tmp))
            parts = video.prepare(clip, "fixture", seconds=2.4, frames=4)
            self.assertEqual([p["type"] for p in parts],
                             ["text"]+["text","image_url"]*4+["input_audio","text"])
            with wave.open(io.BytesIO(base64.b64decode(parts[-2]["input_audio"]["data"]))) as w:
                self.assertEqual((w.getnchannels(),w.getframerate(),w.getsampwidth()),(1,16000,2))
                self.assertTrue(37000 <= w.getnframes() <= 38400)
            self.assertNotEqual(parts[2],parts[8])
            for start, expected in [(0,parts[2]), (1.5,parts[8])]:
                muted = video.prepare(clip,"fixture",start=start,seconds=.6,frames=1,mute=True)
                self.assertEqual([p["type"] for p in muted],["text","text","image_url","text"])
                self.assertEqual(muted[2], expected)
            with self.assertRaises(ValueError):
                video.prepare(clip,"fixture",start=3)
