"""An interrupted XTTS send can recover evidence, never permission to send a second time."""
import json
import threading
import unittest
from unittest.mock import patch

from desk.tests import t_speech_resume_2612 as fixtures
from deskd import rooms
import runner
import transport


class SpeechReceipt(unittest.TestCase):
    setUp = fixtures.SpeechRestart.setUp
    install = fixtures.SpeechRestart.install
    produce = fixtures.SpeechRestart.produce
    interrupt = fixtures.SpeechRestart.interrupt
    restart = fixtures.SpeechRestart.restart

    def accepted(self):
        self.interrupt('delivering')
        job = fixtures.ipc.read(self.receipt)
        self.archive = rooms.archive_path(self.tree, self.chat)
        desk = transport.Desk(self.tree, self.chat, 'Local', 'Test')
        with patch.object(runner, '_room', return_value=desk), patch.object(runner, '_bot', None):
            self.answer = runner.deliver_speech(job, fixtures.NS(path=self.path), lambda: None)
        self.path.unlink()
        return job

    def test_crash_after_archive_recovers_the_same_receipt_without_another_delivery(self):
        self.accepted()
        before = self.archive.read_bytes()
        for _ in range(2):
            result = self.restart()
            self.assertEqual(result['status'], 'delivered')
            self.assertEqual(result['receipt'], self.answer)
            self.assertEqual(self.archive.read_bytes(), before)
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_missing_or_conflicting_evidence_stays_unknown(self):
        job = self.accepted()
        row = json.loads(self.archive.read_bytes())
        for rows in ([], [row, row], [dict(row, text='altered')], [dict(row, message_id='other')],
                     [dict(row, source_audience={'chat':'window','owner':True,'is_dm':True})],
                     [dict(row, media_kind='image')], [dict(row, media_path='media/other.ogg')]):
            fixtures.ipc.write(self.receipt, job)
            self.archive.write_text(''.join(json.dumps(r)+'\n' for r in rows), encoding='utf8')
            before = self.archive.read_bytes()
            result = self.restart()
            self.assertEqual(result['status'], 'unknown')
            self.assertEqual(result['error_phase'], 'delivering')
            self.assertNotIn('receipt', result)
            self.assertEqual(self.archive.read_bytes(), before)
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_changed_artifact_or_no_longer_owned_destination_does_not_confirm(self):
        job = self.accepted()
        target = self.tree / json.loads(self.archive.read_bytes())['media_path']
        original = target.read_bytes()
        target.write_bytes(b'changed')
        self.assertEqual(self.restart()['status'], 'unknown')
        target.write_bytes(original)
        fixtures.ipc.write(self.receipt, job)
        self.run['status'] = 'cancelled'
        self.assertEqual(self.restart()['status'], 'unknown')
        fixtures.ipc.write(self.receipt, job)
        self.run['status'] = 'done'
        rooms.delete(self.tree, self.chat)
        self.assertEqual(self.restart()['status'], 'unknown')
        self.assertFalse(self.archive.exists())
        self.assertEqual([], self.sent)
        self.make.assert_not_called()

    def test_unfinished_or_ambiguous_archive_never_confirms_delivery(self):
        job = self.accepted()
        original = self.archive.read_bytes()
        row = json.loads(original)
        for label, damaged in {
                'missing LF': original.rstrip(b'\r\n'),
                'partial duplicate': original + b'{"delivery_key":"' + row['delivery_key'].encode(),
                'duplicate field': b'{"media_kind":"image",' + original[1:],
                'invalid encoding': b'{"invalid":"\xff"}\n' + original,
                'non-object': original + b'[]\n',
                'invalid constant': original + b'{"invalid":NaN}\n',
                'numeric owner': json.dumps(dict(row, source_audience=dict(
                    row['source_audience'], owner=1))).encode() + b'\n',
                }.items():
            with self.subTest(label=label):
                fixtures.ipc.write(self.receipt, job)
                self.archive.write_bytes(damaged)
                result = self.restart()
                self.assertEqual(result['status'], 'unknown')
                self.assertEqual(result['error_phase'], 'delivering')
                self.assertNotIn('receipt', result)
                self.assertEqual(self.archive.read_bytes(), damaged)
        self.make.assert_not_called()
        self.assertEqual([], self.sent)

    def test_recovery_failure_leaves_a_private_phase_and_reason_not_the_text(self):
        self.interrupt('generating')
        self.make.side_effect = TimeoutError('private failure')
        with self.assertLogs('localharness.async_speech', level='WARNING') as observed:
            result = self.restart()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error_phase'], 'generating')
        self.assertEqual(result['error'], 'TimeoutError')
        self.assertIn('TimeoutError', str(observed.output))
        self.assertNotIn('private failure', str(observed.output))
        self.assertNotIn('точно', str(observed.output))
        self.assertEqual(self.restart()['status'], 'failed')
        self.make.assert_called_once()
        self.assertEqual([], self.sent)

    def test_losing_worker_does_not_unlink_the_new_owners_prepared_copy(self):
        self.interrupt('prepared')
        first, second = self.install(), self.install()
        claimed = threading.Event()
        release = threading.Event()
        original = second._perform

        def wait_for_handoff(job):
            claimed.set()
            release.wait(5)
            original(job)

        check = first._check
        def overlap(job):
            config = check(job)
            if not claimed.is_set() and getattr(overlap, 'opened', False):
                second.start()
                self.assertTrue(claimed.wait(5))
            overlap.opened = True
            return config

        with patch.object(first, '_check', side_effect=overlap), \
                patch.object(second, '_perform', side_effect=wait_for_handoff):
            try:
                first.start()
                first.pending.join()
                self.assertTrue(claimed.is_set())
                self.assertTrue(self.path.exists())
                self.assertEqual(self.sent, [])
            finally:
                release.set()
                second.pending.join()
        self.assertEqual(self.sent, [(self.chat, 'точно {caption}', b'synthetic')])
        self.assertEqual(fixtures.ipc.read(self.receipt)['status'], 'delivered')
        self.assertFalse(self.path.exists())
        self.make.assert_not_called()
