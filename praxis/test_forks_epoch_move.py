"""Offline epoch cutovers in a temporary memory tree; no client or network."""
import json
import os
import unittest
from unittest.mock import patch

import forks_service as service
import frame_epoch as epoch
import group_context as gc
import memory_life as ml
from test_coverage_vs_current import Base, OTHER, ROOM


@unittest.skipUnless(os.name == 'posix', 'offline migration uses POSIX leases')
class EpochMove(Base):
    def setUp(self):
        super().setUp()
        self.state = ml.MEM_DIR / '.state'
        self.enterContext(patch.multiple(epoch, STORE=self.state / 'epoch', _RECEIPT_CACHE=None))
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=ml.MEM_DIR,
                                         GROUPS_DIR=ml.MEM_DIR / 'groups',
                                         STATE_DIR=self.state / 'group_context'))
        self._msg(1, 'synthetic')

    def test_only_controls_follow_the_current_writer(self):
        epoch.flip(ROOM, 'legacy')
        legacy = epoch.load(ROOM)
        legacy.update(n=4, dossier_accumulator={'entries': [{'identity': 'old'}]})
        epoch.path_for(ROOM).write_text(json.dumps(dict(legacy, n=3, tape={'n': 4},
                                                        blocks=['stale'])), encoding='utf8')
        service.maintain('enable')
        with service.service():
            self.assertEqual(epoch.load(ROOM), legacy)
            # Serving consumes the flip. Do not restore it from the old file.
            epoch.serve(ROOM, 1, [('title', 'text', 'old envelope')])
            consumed = dict(legacy, n=5)
            del consumed['pending']
            self.assertNotIn('pending', epoch.load(ROOM))
            epoch.flip(OTHER, 'active only')
            active_only = epoch.load(OTHER)
        service.maintain('rollback')
        self.assertEqual(epoch.load(ROOM), consumed)
        self.assertEqual(epoch.load(OTHER), active_only)
        epoch.flip(ROOM, 'legacy again')
        current = epoch.load(ROOM)
        service.maintain('enable')  # reuse the same projection, not its old envelope
        with service.service():
            self.assertEqual(epoch.load(ROOM), current)
            self.assertEqual(epoch.load(OTHER), active_only)
            epoch.flip(ROOM, 'active')
            expected = dict(epoch.load(ROOM), n=8, dossier_accumulator={'entries': ['new']})
            epoch.path_for(ROOM).write_text(json.dumps(dict(expected, n=5, tape={'n': 8},
                                                           envelope_key=[5, 'old'])), encoding='utf8')
        (self.state / 'forks2.sqlite3').rename(self.state / 'lost.sqlite3')
        service.maintain('rebuild')
        with service.service():
            self.assertEqual(epoch.load(ROOM), expected)
        service.maintain('rollback')
        self.assertEqual(epoch.load(ROOM), expected)
        self.assertEqual(epoch.flip(ROOM, 'next'), 9)

    def _interrupt(self, action):
        replace = service.replace_text

        def after_one(path, text):
            replace(path, text)
            if path.suffix == '.json' and epoch.STORE in path.parents:
                raise OSError('epoch interrupted')

        with patch.object(service, 'replace_text', side_effect=after_one):
            with self.assertRaisesRegex(OSError, 'epoch interrupted'):
                service.maintain(action)

    def test_interrupted_transfer_replays_from_last_complete_writer(self):
        epoch.flip(ROOM, 'before')
        epoch.flip(OTHER, 'also before')
        self._interrupt('enable')
        epoch.flip(ROOM, 'between attempts')
        expected = {key: epoch.load(key) for key in (ROOM, OTHER)}
        service.maintain('enable')
        with service.service():
            for key in expected:
                self.assertEqual(epoch.load(key), expected[key])
                epoch.flip(key, 'after')
                expected[key] = epoch.load(key)
        self._interrupt('rebuild')
        with self.assertRaisesRegex(RuntimeError, 'epoch transfer'), service.service():
            self.fail('incomplete epoch namespace admitted')
        service.maintain('rebuild')
        with service.service():
            for key in expected:
                self.assertEqual(epoch.load(key), expected[key])
        self._interrupt('rollback')
        with self.assertRaisesRegex(RuntimeError, 'interrupted rollback'), service.service():
            self.fail('partial rollback admitted')
        self.assertEqual(service.maintain('rebuild')['mode'], 'rollback')
        service.maintain('rollback')
        for key in expected:
            self.assertEqual(epoch.load(key), expected[key])
