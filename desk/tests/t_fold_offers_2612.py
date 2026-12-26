"""Startup policy and the desk's read-only projection of the shared offer book."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

DESK = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(DESK), str(DESK / 'localharness')]
from deskd import control
import owner_context


class FoldOfferStatus(unittest.TestCase):
    def test_status_is_scoped_and_distinguishes_absence_from_damage(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            path = tree / 'memory/.state/fold_offers.json'
            state = lambda: control.fold_state(tree, 'window')
            self.assertEqual(state()['offer_state'], 'absent')
            path.parent.mkdir(parents=True, exist_ok=True)
            for damage in (b'{', b'[]', b'{"window":null}', b'{"x":{},"x":{}}', b'\xff'):
                path.write_bytes(damage)
                self.assertEqual(state()['offer_state'], 'unavailable')
                self.assertEqual(path.read_bytes(), damage)
            path.write_text('{"-1001":{"count":21}}', encoding='utf8')
            self.assertEqual(state()['offer_state'], 'absent')
            room = {'count': 604, 'fold': 304}
            path.write_text(json.dumps({'window':room, '-1001':{'other':True}}), encoding='utf8')
            self.assertEqual(state()['offer'], room)
            self.assertEqual(state()['offer_state'], 'present')

    def test_context_configuration_survives_failure_and_retries_on_reconfigure(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            life = SimpleNamespace(
                hot_bounds=lambda place: (150, 250, 300, 40000), tape_chars_for=lambda place: 5500,
                fold_offers=mock.Mock(side_effect=[PermissionError('locked'), {'window': {}, '-1001': {}}]),
                clear_fold_offer=mock.Mock(), hot_records=mock.Mock(return_value=[]))
            with self.assertLogs(owner_context.__name__, 'WARNING'):
                p = owner_context.configure(life, {}, tree=tree)
            self.assertEqual(life.hot_bounds('window')[2], p['hard_at'])
            self.assertEqual(life.hot_bounds('-1001')[2], 300)
            life.clear_fold_offer.assert_not_called()
            self.assertEqual(owner_context.configure(life, {}, tree=tree), p)
            life.clear_fold_offer.assert_called_once_with('window')
            self.assertEqual(len((tree / 'memory/context-policy.events.jsonl').read_text().splitlines()), 1)


if __name__ == '__main__':
    unittest.main()
