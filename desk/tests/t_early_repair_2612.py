"""The 80% recommendation is not authorization for an idle model call."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import addressed_replies
import epoch_repair as repair
import frame_epoch
import memory_life as life
import refresh_care
import runner


class RepairPolicy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(repair, BASE=self.root, _HINTS={}, _COOLDOWN={}))
        self.enterContext(patch.dict(os.environ, {
            repair.LEVER: '1', repair._EARLY: '1', 'PRAXIS_FOLD_OFFER': 'on',
            frame_epoch.LEVER: 'on', frame_epoch.ROOMS: '-122', frame_epoch.MAX_CHARS_ENV: '100',
            'PRAXIS_REFRESH_COOLDOWN_SEC': '10'}))
        os.environ.pop(repair.EARLY_REPAIR, None)
        self.chat = '-122'
        self.scope = {'peer_id': self.chat, 'whole_room': True}
        self.selected = dict(complete=True, n=3, scope=self.scope,
                             capacity=dict(within=True, chars=80, cap=100))
        self.care = refresh_care.RefreshCare(life)
        self.enterContext(patch.object(life, 'refresh_debt', return_value={}))

    def test_80_percent_offer_and_emergency_permission_do_not_start_helper(self):
        rows = [dict(line='a'*40, tokens=5, ts=i) for i in (1, 2)]
        with patch.object(life, 'hot_bounds', return_value=(3, 20, 50, 9999)):
            pressure = life._fold_pressure(rows, place='window', tape_chars=100)
            plan = life._plan_authored_hot(rows, pressure, 'window')
            self.assertEqual(plan['reason'], 'early_capacity')
            self.assertFalse(plan['hard'])
        self.assertTrue(repair.enabled())
        with patch.object(frame_epoch, 'load') as load, patch.object(repair, '_recap') as recap:
            repair.offer_archive_check(self.chat, self.selected)
            self.assertIsNone(repair.next_archive_check())
            self.care._pay(self.chat)
            load.assert_not_called()
            recap.assert_not_called()
        self.assertFalse(repair.directory().exists())

    def test_disabling_after_queue_prevents_model_call(self):
        os.environ[repair.EARLY_REPAIR] = '1'
        repair.offer_archive_check(self.chat, self.selected)
        hint = repair.next_archive_check()
        self.assertIsNotNone(hint)
        os.environ.pop(repair.EARLY_REPAIR)
        with patch.object(repair, '_recap') as recap:
            self.assertIsNone(repair.check_archive(hint))
            recap.assert_not_called()

    def test_unbound_parked_request_is_not_closed_by_a_different_run(self):
        wake = dict(mid=13, message_ts=2, kind='mention', addressed=True, query='question',
                    name='Alice', sender_id=5, is_owner=False, known=True, family=False)
        rid = repair.park(self.chat, wake, self.selected, 'overflow')
        message = {'role': 'user', 'content': 'other account'}
        with addressed_replies.bind(self.root, self.chat):
            addressed_replies.stage([message], [13])
            addressed_replies.presented('run-other', [message])
            self.assertTrue(addressed_replies.accepted(self.root, 'run-other', self.chat, 14,
                                                        delivery_key='telegram:-122:14'))
        self.assertTrue(addressed_replies.covered(self.root, 'run-other', 13))
        self.assertEqual([item['id'] for item in repair.pending()], [rid])
        repair.note('covered_by_reply', request=repair.pending()[0], observed_message_id=13)
        self.assertEqual(repair.pending(), [])

    def test_legacy_core_does_not_get_paid_idle_work(self):
        legacy = SimpleNamespace(offer_saved_archive_check=Mock())
        os.environ[repair.EARLY_REPAIR] = '1'
        with patch.dict(sys.modules, epoch_repair=legacy):
            self.care._pay(self.chat)
            legacy.offer_saved_archive_check.assert_not_called()
            self.assertEqual(refresh_care.runtime_knobs()[repair.EARLY_REPAIR], '0')

    def test_startup_table_reports_effective_permission_not_requested_setting(self):
        agent = SimpleNamespace(ChannelContext=Mock(), offered_tools_for=lambda ctx: [], catalog_tools_for=lambda ctx: [])
        cfg = {'env': {repair.EARLY_REPAIR: '1', 'SMTP_PASSWORD': 'dummy-fixture'}}
        os.environ[repair.EARLY_REPAIR] = '1'
        with patch.multiple(runner, _agent=agent, _git_state=Mock(return_value={}),
                            _brain_ready=Mock(return_value=False), _sandbox_state=Mock(return_value={}),
                            _computer_state=Mock(return_value={}), _shut_anatomy=Mock()), \
                patch.object(runner.broker, 'state', return_value={}):
            for key, value, expected in [(repair.LEVER, '0', '0'), (repair._EARLY, '0', '0'),
                                         (frame_epoch.LEVER, 'off', '0'), (frame_epoch.ROOMS, '', '0'),
                                         ('PRAXIS_REFRESH_COOLDOWN_SEC', '0', '0'), (repair.LEVER, '1', '1')]:
                with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                    target = self.root / 'memory/.state/anatomy.json'
                    target.unlink(missing_ok=True)
                    runner._write_anatomy(self.root, cfg)
                    knobs = json.loads(target.read_text(encoding='utf8'))['knobs']
                    self.assertEqual(knobs[repair.EARLY_REPAIR], expected)
                    self.assertNotIn('dummy-fixture', str(knobs))
