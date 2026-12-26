import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import speech_input as s


class SpeechInputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dir = self.root / "memory/.state/speech"
        p = patch.dict(os.environ, {"PRAXIS_BASE": tmp.name})
        p.start()
        self.addCleanup(p.stop)

    def save(self, role="owner", **fields):
        return s.configure(self.dir, dict(s.DEFAULT, **fields), role, write=True)

    def test_initial_read_has_no_side_effect(self):
        self.assertEqual(s.settings(), s.DEFAULT)
        self.assertFalse(self.dir.exists())

    def test_owner_device_only(self):
        self.assertFalse(self.save(role="guest")["ok"])
        self.assertFalse(s.configure(self.dir, None, "guest")["ok"])
        self.assertTrue(self.save(role="device", recognition="auto")["ok"])

    def test_strict_settings(self):
        for invalid in [dict(recognition="unknown"), dict(video_audio=0),
                        dict(video_frames=True), dict(video_frames=13), dict(url="bad")]:
            self.assertFalse(self.save(**invalid)["ok"])
        self.assertFalse(self.dir.exists())

    def test_revision_and_independent_voice(self):
        self.dir.mkdir(parents=True)
        voice = self.dir / "selection.json"
        voice.write_bytes(b"untouched")
        value = self.save(recognition="auto", video_audio=False)["settings"]
        self.assertEqual(s.settings(), value)
        self.assertEqual(self.save(recognition="astra")["error"], "revision_conflict")
        self.assertEqual(voice.read_bytes(), b"untouched")
        self.assertFalse(s.settings()["video_audio"])

    def test_corrupt_config_never_forwards(self):
        self.dir.mkdir(parents=True)
        (self.dir / s.NAME).write_bytes(b"null")
        self.assertEqual(s.effective()["recognition"], "whisper")
        self.assertFalse(s.effective()["video_audio"])

    def test_routing(self):
        for mode, owner, native in [("whisper", True, False), ("auto", False, False),
                                   ("auto", True, True), ("astra", False, True)]:
            local = Mock(return_value="local")
            with patch.object(s, "effective", return_value=dict(recognition=mode)), \
                    patch.object(s, "_pcm", return_value=b"xx") as pcm, \
                    patch.object(s, "_astra", return_value="native") as relay:
                self.assertEqual(s.transcribe_incoming("audio", local, owner_dm=owner),
                                 "native" if native else "local")
                self.assertEqual((pcm.call_count, relay.call_count, local.call_count),
                                 (int(native), int(native), int(not native)))

    def test_fallback_once(self):
        self.save(recognition="astra")
        for decoded, error in [(None, None), (b"xx", None), (b"xx", TimeoutError())]:
            local = Mock(return_value="all")
            with patch.object(s, "_pcm", return_value=decoded), \
                    patch.object(s, "_astra", return_value=None, side_effect=error) as relay:
                self.assertEqual(s.transcribe_incoming("original", local, owner_dm=False), "all")
                local.assert_called_once_with("original")
                self.assertEqual(relay.called, bool(decoded))

    def test_reject_long_or_playlist(self):
        f = self.root / "audio"
        f.write_bytes(b"#EXTM3U\nfile:///etc/hosts")
        with patch.object(s.subprocess, "run") as run:
            self.assertIsNone(s._pcm(f))
            run.assert_not_called()
            f.write_bytes(b"OggS" + bytes(8))
            run.return_value.stdout = bytes(19200002)
            self.assertIsNone(s._pcm(f))
            run.return_value.stdout = bytes(19200000)
            self.assertEqual(len(s._pcm(f)), 19200000)
            self.assertIn("600.1", run.call_args.args[0])
            run.return_value.stdout = bytes(960002)
            self.assertEqual(len(s._pcm(f)), 960002)
            run.return_value.stdout = b"x"
            self.assertIsNone(s._pcm(f))

    def test_real_ten_minute_wav_and_next_sample(self):
        import shutil, wave
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg needed")
        path = self.root / "limit.wav"
        for extra in (0, 1):
            with wave.open(str(path), "wb") as w:
                w.setparams((1, 2, 16000, 0, "NONE", "NONE"))
                w.writeframes(bytes(19200000 + 2 * extra))
            result = s._pcm(path)
            if extra:
                self.assertIsNone(result)
            else:
                self.assertEqual(len(result), 19200000)

    def test_long_read_timeout_without_retries(self):
        import llm
        from unittest.mock import MagicMock
        client = MagicMock(base_url="http://localhost:5011/v1")
        response = Mock(text="готово", stop_reason="end_turn", usage={})
        with patch.object(llm, "_client_for", return_value=client), \
                patch.object(llm, "_openai_from_stream", return_value=response), \
                patch.object(llm, "_usage_add"):
            for count, timeout in [(960000, 15), (960002, 150)]:
                self.assertEqual(s._astra(bytes(count)), "готово")
                kw = client.with_options.call_args.kwargs
                self.assertEqual(kw["max_retries"], 0)
                self.assertEqual(kw["timeout"], timeout)
                self.assertEqual(kw["http_client"].timeout.read, timeout)
                self.assertFalse(kw["http_client"].trust_env)

    def test_video_audio_off_cannot_be_overridden(self):
        import video_read
        self.save(video_frames=4, video_audio=False)
        with patch.object(video_read, "prepare", side_effect=ValueError()) as prepare:
            with self.assertRaises(ValueError):
                video_read.read("file", "question", mute=False)
            prepare.assert_called_once_with("file", "question", mute=True, frames=4)

    def test_return_to_exact_fish_profile(self):
        from fish_tts_client import FishProfile
        from fish_voice_ui import FishVoiceUI
        ui = FishVoiceUI(self.root, self.root / "cache")
        self.addCleanup(ui.close)
        old = FishProfile("example", language="ru", speed=1.2, normalize=False)
        ui.settings.retain_profile(old)
        self.assertEqual(ui._profile(dict(profile_id=old.profile_id)), old)
        body = dict(request_id="a"*32, provider="fish", profile_id=old.profile_id,
                    enabled=True, expected_revision="legacy-xtts")
        saved = ui.dispatch("selection", {}, body, "owner")
        self.assertEqual(saved["profile_id"], old.profile_id)
        self.assertEqual(ui.dispatch("selection", {}, body, "owner"), saved)
        self.assertFalse(ui.dispatch("selection", {}, dict(body, voice_id="bad"), "owner")["ok"])
