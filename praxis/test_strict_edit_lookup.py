"""Edit replay always checks source bytes, including warm negative results."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import memory_life as life
import room_graphs as rg
from test_coverage_vs_current import Base, ROOM, OTHER


class StrictEdits(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE='on', PRAXIS_VOLATILE_ROOM_GRAPH='1'))
        self.enterContext(patch.object(life, '_EVENTS_CACHE', {}))
        self.enterContext(patch.object(rg, '_cached', rg.OrderedDict()))
        self.path = life._event_file(300)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def find(self, sid='1:edit:x'):
        return life.iter_events(chat_id=ROOM, kinds={'conversation_message'},
                                where=life.EditSource(sid), strict=True)

    def test_warm_hit_and_miss_reparse_only_matching_rows(self):
        self._msg(1, 'first', ts=300)
        life._event_file_records(self.path)
        life.append_event('conversation_message', chat_id=ROOM, source_id='1:edit:x', ts=320,
                          text='second', meta={'revision_order': 3})
        life.append_event('conversation_message', chat_id=OTHER, source_id='1:edit:x', ts=310,
                          text='foreign')
        life.append_event('conversation_message', chat_id=ROOM, source_id='1:edit:x', ts=305,
                          text='earlier')
        day = life._event_file_records(self.path)
        with patch.object(life.json, 'loads', wraps=json.loads) as loads:
            self.assertEqual(self.find('2:edit:y'), [])
            self.assertFalse(any('conversation_message' in str(c) for c in loads.call_args_list))
        result = self.find()
        self.assertEqual([r['text'] for r in result], ['earlier', 'second'])
        result[-1]['meta']['revision_order'] = 88
        self.assertEqual(self.find()[-1]['meta']['revision_order'], 3)
        self.assertIs(day, life._event_file_records(self.path))
        life.bind_place(ROOM, [OTHER])
        self.assertEqual([r['text'] for r in self.find()], ['earlier', 'foreign', 'second'])

    def test_damage_is_not_absence(self):
        for raw in (b'{"k":"a\xff"}\n', b'{broken\n'):
            self.path.write_bytes(raw)
            life._event_file_records(self.path)
            with self.assertRaises(ValueError):
                self.find()
        self.path.write_bytes(b'{}\n')
        self.find()
        with patch.object(Path, 'open', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                life._event_file_records(self.path, strict=True, _edit='1:edit:x')

    def test_digest_catches_replacement_even_when_cached_stamp_matches(self):
        self.path.write_bytes(b'{"kind":"conversation_message","source_id":"1:edit:\\u0078"}\n')
        self.assertEqual(len(life._event_file_records(self.path)), 1)
        self.assertEqual(len(life._event_file_records(self.path, strict=True, _edit='1:edit:x')), 1)
        old = self.path.stat()
        self.path.write_bytes(self.path.read_bytes().replace(b'0078', b'0079'))
        with patch.object(Path, 'stat', return_value=old):
            self.assertEqual(life._event_file_records(self.path, strict=True, _edit='1:edit:x'), [])

    def test_append_during_graph_cut_and_cold_coverage_only(self):
        row = self._msg(1, 'old', ts=300)
        self._compact([row])
        life._both_graphs(ROOM, _ordinary=True)
        self.assertTrue(rg._cached)
        self._msg(2, 'other', ts=310)
        cut = rg._cut
        calls = 0
        def race(root):
            nonlocal calls
            calls += 1
            if calls == 2:
                life.append_event('conversation_message', chat_id=ROOM, source='telegram',
                                  source_id='1:edit:x', text='new', ts=320, direction='in')
            return cut(root)
        with patch.object(rg, '_cut', side_effect=race), patch.object(
                life, '_filter_compact_graph', side_effect=AssertionError('full fallback')):
            result = life._both_graphs(ROOM, _ordinary=True)
        self.assertFalse(result[0])
        self.assertTrue(result[1])
        self.assertEqual(result, life._both_graphs(ROOM))
        rg._cached.clear()
        self.assertEqual(result, life._both_graphs(ROOM, _ordinary=True))
        self.assertTrue(rg._cached)
        self._msg(3, 'next', ts=335)
        with patch.object(life, '_filter_compact_graph', side_effect=AssertionError('full fallback')):
            self.assertEqual(result, life._both_graphs(ROOM, _ordinary=True))
