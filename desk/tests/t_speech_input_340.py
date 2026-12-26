"""Real window and Telegram admission. No real network, accounts or speakers."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK),str(DESK/'localharness'),os.getenv('HELENE_TREE_SRC',str(DESK.parent/'helene/core'))]
import runner
import telegram_inputs
import video_read


class Speech(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.prefs = dict(enabled=True, recognition="auto")
        self.recognition = Mock()
        self.recognition.current.return_value = (dict(ready=True), "local")
        self.recognition.transcribe.return_value = "whisper"
        self.enterContext(patch.multiple(runner, _tree=self.home, _recognition=self.recognition,
                                         _voice_config_path=self.home/'settings'))
        self.enterContext(patch.object(runner.boot, 'read_config_text',
                          side_effect=lambda path: json.dumps(dict(voice=self.prefs))))
        self.ask = self.enterContext(patch.object(video_read, '_ask', return_value='astra'))
        self.decode = self.enterContext(patch.object(video_read, 'short_audio', return_value={}))

    def window(self):
        rel = 'attachments/stamp/voice-1.ogg'
        f = self.home/'memory/.control/desk_inbox'/rel
        f.parent.mkdir(parents=True,exist_ok=True)
        f.write_bytes(b'original')
        return rel,f

    def telegram(self, index, *, owner=True, private=True):
        f = self.home/'memory/telegram-media'/f'{index}.ogg'
        f.parent.mkdir(parents=True,exist_ok=True)
        f.write_bytes(b'original')
        return dict(room='11' if private else '-100', sender_id='11' if owner else '22',
                    is_dm=private, owner_id='11', input_text='caption', nonce='fixture',
                    message_id=str(index), row=dict(media_path=f.relative_to(self.home).as_posix(),
                    media_source={'voice':{}}, media_kind='audio'))

    def test_owner_window_one_admission_reuses_receipt(self):
        rel, f = self.window()
        for _ in range(2):
            heard, rest = runner._hear_attachments([rel, 'note.pdf'])
            self.assertIn('astra',heard[0])
            self.assertEqual(rest,['note.pdf'])
        self.assertEqual(self.ask.call_count,1)
        self.assertEqual(runner.voice_admission.state(f)['provider'],'astra')
        self.recognition.transcribe.assert_not_called()

    def test_telegram_owner_only_then_explicit_other_chats_and_bound_replay(self):
        own = self.telegram(1)
        item = telegram_inputs.prepare(runner,own)
        self.assertIn('astra',item['message']['content'])
        own.update(speech_sha256=item['speech_sha256'])
        self.assertEqual(telegram_inputs.prepare(runner,own,bound=True)['message'],item['message'])
        music = self.telegram(7)
        music['row']['media_source'] = dict(audio={})
        for record in [self.telegram(2,private=False),self.telegram(3,owner=False),music]:
            self.assertIn('whisper',telegram_inputs.prepare(runner,record)['message']['content'])
        self.assertEqual(self.ask.call_count,1)
        self.prefs['recognition']='astra'
        self.assertIn('astra',telegram_inputs.prepare(runner,self.telegram(4,private=False))['message']['content'])
        self.assertEqual(self.ask.call_count,2)

    def test_disabled_no_model_preserves_caption_without_fabricated_transcript(self):
        self.prefs['enabled']=False
        record=self.telegram(5)
        body=telegram_inputs.prepare(runner,record)['message']['content']
        self.assertIn('caption',body)
        self.assertNotIn('[Транскрипт',body)
        self.recognition.transcribe.assert_not_called()
        self.ask.assert_not_called()

    def test_lost_reply_and_fallback_original_never_retry_astra(self):
        self.ask.side_effect=TimeoutError
        self.recognition.transcribe.side_effect=RuntimeError('no model')
        rel, f = self.window()
        heard,_=runner._hear_attachments([rel])
        self.assertNotIn('[Транскрипт',heard[0])
        self.recognition.transcribe.assert_called_once_with(f)
        self.recognition.transcribe.side_effect=None
        runner.voice_admission.retry(f)
        self.assertIn('whisper',runner._hear_attachments([rel])[0][0])
        self.assertEqual(self.ask.call_count,1)
        self.assertEqual(f.read_bytes(),b'original')

    def test_over_limit_never_sends_and_whisper_is_default(self):
        rel, f = self.window()
        self.decode.side_effect=ValueError("audio_too_long")
        self.assertIn('whisper',runner._hear_attachments([rel])[0][0])
        self.recognition.transcribe.assert_called_once_with(f)
        self.prefs.pop('recognition')
        self.assertIn('whisper',telegram_inputs.prepare(runner,self.telegram(6))['message']['content'])
        self.assertEqual(self.decode.call_count,1)
        self.ask.assert_not_called()


if __name__ == "__main__":
    unittest.main()
