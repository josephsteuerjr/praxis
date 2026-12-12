"""A file-only window delivery is archived without an empty conversational event."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from localharness.transport import Desk


class EmptyWindowDeliveries(unittest.TestCase):
    def test_file_only_delivery_keeps_archive_and_receipt_without_blank_life_event(self):
        with tempfile.TemporaryDirectory() as folder:
            life = Mock()
            room = Desk(Path(folder), 'window', 'Owner', 'Window', memory_life=life)
            receipt = room.deliver('', media_path='artifacts/a.patch', media_kind='document')
            row = json.loads((Path(folder) / 'memory/groups/window.jsonl').read_text(encoding='utf-8').splitlines()[-1])
            self.assertEqual(row['media_path'], 'artifacts/a.patch')
            self.assertEqual(row['media_kind'], 'document')
            self.assertTrue(receipt)
            self.assertEqual(room.sent, [''])
            life.record_message.assert_not_called()

    def test_python_file_hook_replay_after_window_restart_retains_one_attachment(self):
        from localharness import transport
        from types import SimpleNamespace
        from contextvars import ContextVar
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder)
            source = tree/'check.txt'
            source.write_bytes(b'checked bytes')
            key = 'telegram-outbox:run-fixture:tool:one'
            scope = ContextVar('execution', default={'idempotency_key':key})
            agent = SimpleNamespace(_TELETHON={}, _TOOL_EXECUTION=scope, TOOL_IMPL={})
            def deliver():
                desks = transport.Desks(tree, 'Owner', 'Window')
                transport.install(agent, desks)
                return agent._TELETHON['send_file'](str(source), 'fixture', 'window')
            first = deliver()
            self.assertEqual(first, deliver())
            lines = (tree/'memory/groups/window.jsonl').read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            row = json.loads(lines[0])
            self.assertEqual(row['delivery_key'], key)
            self.assertIn(row['message_id'], first)
            self.assertEqual((tree/row['media_path']).read_bytes(), b'checked bytes')
            source.write_bytes(b'other')
            with self.assertRaises(ValueError):
                deliver()
            self.assertEqual((tree/'memory/groups/window.jsonl').read_text(encoding="utf-8").splitlines(), lines)

    def test_nonempty_whitespace_incoming_and_media_marker_are_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            life = Mock()
            room = Desk(Path(folder), 'window', 'Owner', 'Window', memory_life=life)
            for value, direction in [(' exact\n', 'out'), (' ', 'out'), ('', 'in'), ('[attachment: a.patch]', 'out')]:
                with self.subTest(value=value, direction=direction):
                    life.reset_mock()
                    room.life(value, direction=direction, actor='Agent', source_id='fixture')
                    life.record_message.assert_called_once()
                    self.assertEqual(life.record_message.call_args.args[:2], ('window', value))


if __name__ == '__main__':
    unittest.main()
