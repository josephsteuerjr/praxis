"""Bootguard must keep a pin-aware file reader, even while still on SQL."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

import bootguard as bg
import forks_runtime as runtime
import forks_service as service
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base, ROOM


@unittest.skipUnless(os.name == 'posix', 'offline service uses flock')
class BootguardReturn(Base):
    def setUp(self):
        super().setUp()
        self.state = life.MEM_DIR / '.state'
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
            GROUPS_DIR=life.MEM_DIR/'groups', STATE_DIR=self.state/'group_context', _KEY_CACHE={}))
        self.enterContext(patch.object(bg, 'BASE', self.tmp))
        self.git = self.enterContext(patch.object(bg, '_git', side_effect=self.target))

    @staticmethod
    def target(*args):
        # Both commits know this SQL schema; only one can read pins on files.
        missing = args == ('cat-file', '-e', 'old:forks_file_view.py')
        return SimpleNamespace(returncode=int(missing), stdout=f'VERSION = {runtime.VERSION}\n')

    def preserve(self):
        self._msg(41, 'Before')
        self.assertTrue(gc.observe_message(peer_id=ROOM, topic_id=None, message_id=41,
            sender_id=2, sender_name='Николай', reply_to_message_id=None, timestamp=1,
            edited_at=100, text='ArchiveWitness', origin='live'))
        self.assertEqual(service.maintain('migrate-preserving')['dated']['unconfirmed'], 1)
        with service.runner():
            self._delete(41, ts=150)

    def test_pins_require_target_reader_before_and_after_return(self):
        self.preserve()
        for mode in ('active', 'legacy'):
            if mode == 'legacy':
                service.maintain('rollback')
            self.assertEqual(service._mode(life.MEM_DIR), mode)
            # Neither a local copy nor an import failure determines target support.
            (self.tmp/'forks_file_view.py').write_bytes(b'invalid python !!!')
            self.git.reset_mock()
            with self.assertLogs(bg.log, level='CRITICAL'):
                self.assertFalse(bg.rollback('old'))
            self.git.assert_called_with('cat-file', '-e', 'old:forks_file_view.py')
            self.assertNotIn(call('reset', '--hard', 'old'), self.git.call_args_list)
            self.assertTrue(bg.rollback('new'))
            self.git.assert_called_with('reset', '--hard', 'new')

    def test_losing_or_emptying_receipt_cannot_authorize_downgrade(self):
        self.preserve()
        service.maintain('rollback')
        path = self.state/'forks.dated.json'
        path.write_bytes(b'{"schema":"praxis.forks.dated.v4","unconfirmed":[]}\n')
        with self.assertLogs(bg.log, level='WARNING'):
            self.assertFalse(bg.rollback('old'))
            path.unlink()
            self.assertFalse(bg.rollback('old'))
            (self.state/'forks.service').unlink()  # archive-only seal remains
            self.assertFalse(bg.rollback('old'))
            (self.state/'forks.archive-only.json').unlink()  # epoch still proves enrollment
            self.assertFalse(bg.rollback('old'))
        self.git.assert_not_called()

    def test_no_pins_preserves_old_file_rollback(self):
        self._msg(41, 'Ordinary')
        self.assertTrue(bg.rollback('old'))  # never enrolled
        service.maintain('migrate-preserving')  # valid receipt, empty pins
        service.maintain('rollback')
        self.assertTrue(bg.rollback('old'))
        self.assertEqual(self.git.call_args_list, [call('reset', '--hard', 'old')] * 2)
