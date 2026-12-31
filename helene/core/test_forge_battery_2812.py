"""A diff review exports the whole candidate, never the base or diff side."""
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import forge
import forge_battery as battery
import forge_review as review
import frame_language as language


class FrozenDiff(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manifests = {}
        for side in ('candidate', 'base', 'diff'):
            folder = self.tmp / side
            folder.mkdir()
            (folder / 'source.py').write_bytes((side + '\r\n').encode())
            manifests[side] = review.inventory(folder)
        raw = review.encoded({'scope': 'proposal diff', 'manifests': manifests})
        (self.tmp / 'subject.json').write_bytes(raw)
        self.record = dict(kind='review', task_id='code-12345670', subject_sha256=review.digest(raw))
        self.enterContext(patch.object(review, '_record', return_value=(self.tmp, self.record)))
        self.enterContext(patch.object(review, '_review_lock', return_value=nullcontext()))
        self.enterContext(patch.object(forge, '_admission_reason', return_value=''))
        self.enterContext(patch.object(battery.forge_intelligence, 'verification_plan',
                                       return_value={'checks': [{'command': 'python -m unittest'}]}))
        self.enterContext(patch.object(forge, 'get', side_effect=lambda tid: {'id': tid, 'status': 'active'}))
        self.save = self.enterContext(patch.object(forge, '_save_task'))
        self.start = self.enterContext(patch.object(forge, 'start'))

    def test_typed_reply_not_a_localized_caption_binds_verification(self):
        self.start.return_value = forge.TaskStartReply('coding-задача code-ffffffff', 'code-12345678')
        with patch.object(language, 'settings', return_value={'lang': 'en', 'agent': {'frame_language': 'zh'}}):
            outcome = battery.prepare('code-12345670', 'review-1234567890123456')
        self.assertEqual(outcome['task_id'], 'code-12345678')
        self.assertFalse(outcome['qualified'])
        self.assertEqual((Path(outcome['root']) / 'source.py').read_bytes(), b'candidate\r\n')
        with language.use('zh'):
            self.assertEqual(self.start.call_args.args[0], language.text('forge.battery.goal', sha=outcome['candidate_sha256']))
            self.assertEqual(outcome['execution_contract'], language.text('forge.battery.contract'))
        self.save.assert_called_once()

    def test_unmanifested_file_prevents_export(self):
        (self.tmp / 'candidate' / 'extra.py').write_bytes(b'unreviewed')
        with self.assertRaises(review.PreflightRefusal):
            battery.prepare('code-12345670', 'review-1234567890123456')
        self.start.assert_not_called()
        self.assertFalse((self.tmp / 'verification').exists())

    def test_plain_caption_with_an_id_does_not_confirm_admission(self):
        self.start.return_value = 'coding-задача code-ffffffff'
        with self.assertRaises(ValueError) as error:
            battery.prepare('code-12345670', 'review-1234567890123456')
        self.assertIn(self.start.return_value, str(error.exception))
        self.save.assert_not_called()
