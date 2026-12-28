"""Desktop per-run reply evidence, not the server's per-topic JSONL watermark.

The live ingress and Bot API consumers are covered by t_addressed_context_230.
These checks exercise atomic publication, replay and corruption in the core.
"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import addressed_replies as receipts
from test_group_wake_snapshot import runner


class AddressedReplies(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(receipts, 'BASE', self.root))
        self.chat = '-700__topic__8'
        self.run = 'run-addressed'
        self.path = receipts._path(self.root, self.run)

    def offer(self, ids):
        messages = [{'role': 'user', 'content': 'fixture'}]
        with receipts.bind(self.root, self.chat):
            receipts.stage(messages, ids)
            receipts.dispatch(self.run, messages)
        return messages

    def accept(self, **kw):
        return receipts.safe_accepted(self.root, self.run, self.chat, '100',
                                      delivery_key='reply-key', **kw)

    def covered(self, mid):
        return receipts.covered(self.root, self.run, mid)

    def test_receipt_is_restart_safe_monotonic_and_exact_topic(self):
        messages = self.offer(['20', '25'])
        self.assertFalse(self.accept())  # dispatch is not presentation
        receipts.presented(self.run, [{'role': 'user', 'content': 'other'}])
        self.assertFalse(self.accept())
        receipts.presented(self.run, messages)
        self.assertFalse(receipts.accepted(self.root, self.run, '-700__topic__9', '100',
                                           delivery_key='other-topic'))
        self.assertFalse(self.covered(20))
        self.assertTrue(self.accept())
        self.assertTrue(self.accept())
        self.assertEqual(len(json.loads(self.path.read_text('utf8'))['replies']), 1)
        self.assertTrue(self.covered(20))
        self.assertTrue(self.covered(25))
        self.assertFalse(self.covered(22))
        self.assertFalse(self.covered(100))
        self.assertFalse(receipts.covered(self.root, 'another-run', 20))
        receipts.presented(self.run, self.offer(['19']))
        self.assertFalse(self.accept())  # replay cannot broaden the original evidence
        self.assertFalse(self.covered(19))
        self.assertTrue(receipts.accepted(self.root, self.run, self.chat, '101', delivery_key='second'))
        self.assertTrue(self.covered(19))
        self.assertTrue(self.covered(25))

    def test_partial_narration_and_media_are_not_answer_receipts(self):
        request = [{'role': 'user', 'content': 'same text'}]
        with receipts.bind(self.root, self.chat):
            receipts.stage_initial(request, [{'id': '1'}, {'id': '2', 'direction': 'out'},
                                             {'id': '3', 'meta': {'media_kind': 'voice'}}])
            receipts.presented(self.run, [dict(request[0])])
            self.assertFalse(self.accept())  # equal text is not the same live occurrence
            receipts.presented(self.run, request)
        self.assertFalse(self.accept(complete=False))
        self.assertFalse(self.accept(purpose='narrate'))
        self.assertFalse(self.covered('1'))
        self.assertTrue(self.accept())
        self.assertTrue(self.covered('1'))
        self.assertFalse(self.covered('2'))
        self.assertFalse(self.covered('3'))

    def test_broken_index_never_authorizes_suppression_or_overwrites_evidence(self):
        receipts.presented(self.run, self.offer(['20']))
        self.assertTrue(self.accept())
        damaged = self.path.read_bytes() + b'{"partial":'
        self.path.write_bytes(damaged)
        self.assertFalse(self.covered(20))
        self.assertFalse(self.accept())
        self.assertEqual(self.path.read_bytes(), damaged)

    def test_failed_publication_preserves_previous_index_and_allows_retry(self):
        receipts.presented(self.run, self.offer(['20']))
        before = self.path.read_bytes()
        with patch.object(Path, 'replace', side_effect=OSError('synthetic disk failure')):
            self.assertFalse(self.accept())
        self.assertFalse(self.covered(20))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])
        self.assertTrue(self.accept())
        self.assertTrue(self.covered(20))

    def test_zero_addressed_cooldown_hot_reload_preserves_ambient(self):
        perception = runner.perception
        with patch.object(perception, 'STATE_PATH', self.root / 'perception.json'), \
                patch.object(perception, '_journal'), patch.object(perception, '_spine'), \
                patch.object(perception, '_CACHE', {'mtime': None, 'data': {}}):
            perception.set_knob('cooldown_group', 360, by='egor')
            perception.set_knob('cooldown_addressed', 360, by='egor')
            self.assertEqual(runner._cooldown(False, addressed=True), 360)
            perception.set_knob('cooldown_addressed', 0, by='egor')
            self.assertEqual(runner._cooldown(False, addressed=True), 0)
            self.assertEqual(runner._cooldown(False, 'quiet', addressed=True), 0)
            self.assertEqual(runner._cooldown(False, addressed=False), 360)
