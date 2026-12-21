"""A voice card's question gets an answer it can rest on (3.1.1).

Until 3.1.0 each refusal of `/api/voice/attachment` raised ValueError. The tunnel answered
500 and logged a WARNING with a traceback per request, and the window, which stopped asking
only on `ready`, asked again 2.5 s later. On 06.12.2026 one chat with missing voice files
had written 6.5 GB into the channel log that way, at up to eight requests a second.

No models, credentials, live profiles or application service. Run from root:
python desk/tests/t_voice_attachment_answers_0612.py
"""
from __future__ import annotations
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK / 'localharness')]
import deskapp
from localharness import voice_admission


class VoiceAttachmentAnswers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='.voice-answers-0612-')
        self.addCleanup(self.temp.cleanup)
        self.tree = Path(self.temp.name)
        inbox = self.tree / 'memory/.control/desk_inbox'
        self.voice, self.note = ['memory/.control/desk_inbox/' + path for path in deskapp._write_attachments(inbox, 'stamp', [
            {'name': 'voice-stamp.webm', 'mime': 'audio/webm', 'data': b'local synthetic audio'},
            {'name': 'report.txt', 'mime': 'text/plain', 'data': b'report'}])]
        (self.tree / 'soul').mkdir()
        (self.tree / 'soul/private.md').write_text('not an attachment', encoding='utf-8')

    def ask(self, method, path, body=None):
        with patch.object(deskapp.readers, 'tree', lambda: self.tree):
            return asyncio.run(deskapp._tunnel_dispatch(method, path, body, local=True, role='owner'))

    def test_missing_attachment_is_one_quiet_answer(self):
        with self.assertNoLogs('frame.desk', level='WARNING'):
            reply = self.ask('GET', '/api/voice/attachment?path=memory/telegram-media/missing.ogg')
        self.assertEqual((reply['status'], reply['code']), (404, 'no_artifact'))
        self.assertIn('не найдено', reply['error'])

    def test_outside_tree_and_non_audio_are_refusals_not_crashes(self):
        with self.assertNoLogs('frame.desk', level='WARNING'):
            outside = self.ask('GET', '/api/voice/attachment?path=soul/private.md')
            not_audio = self.ask('GET', '/api/voice/attachment?path=' + self.note)
        self.assertEqual((outside['status'], outside['code']), (404, 'no_artifact'))
        self.assertEqual(not_audio['status'], 415)
        self.assertEqual(not_audio['error'], 'This attachment is not audio')

    def test_retry_without_a_failed_transcription_is_a_refusal(self):
        with self.assertNoLogs('frame.desk', level='WARNING'):
            reply = self.ask('POST', '/api/voice/attachment', {'path': self.voice})
        self.assertEqual((reply['status'], reply['error']), (409, 'No failed transcription to retry'))

    def test_state_and_retry_are_still_answered_through_the_tunnel(self):
        source = self.tree / self.voice
        voice_admission._write(source, {'status': 'error', 'error': 'ASR offline'})
        state = self.ask('GET', '/api/voice/attachment?path=' + self.voice)
        self.assertEqual(state['status'], 200)
        self.assertEqual((state['body']['status'], state['body']['can_retry']), ('error', True))
        retry = self.ask('POST', '/api/voice/attachment', {'path': self.voice})
        self.assertEqual(retry['status'], 200)
        self.assertTrue(retry['body']['retry_requested'])


if __name__ == '__main__':
    unittest.main()
