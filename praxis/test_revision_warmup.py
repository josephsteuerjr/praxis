"""Startup priming is a hint. Every subsequent admission must prove its inputs."""
from collections import OrderedDict
import os
from unittest.mock import patch

from test_coverage_vs_current import Base, ROOM
import memory_life as life
import room_graphs as rg
import room_revisions as rr


class Warmup(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE='on',
                                    PRAXIS_VOLATILE_ROOM_GRAPH='1', PRAXIS_WARM_INGRESS='1'))
        self.enterContext(patch.object(rr, '_slots', OrderedDict()))
        self.enterContext(patch.object(rg, '_cached', OrderedDict()))
        self.enterContext(patch.object(life, '_EVENTS_CACHE', {}))

    def test_hot_revisions_keep_canonical_results(self):
        self._msg(301, "old", ts=1000)
        self._msg(302, "nearby", ts=1001)
        for i in [2, 3]:
            life.record_message(ROOM, "edited", source_id=f"301:edit:{i}",
                                ts=1001+i, dedupe_key=f"revision-{i}", revision_order=i)
        state = life._state_path(ROOM)
        saved = state.read_bytes()
        rr._slots.clear()
        with patch.object(life, "_save_state", side_effect=AssertionError("warmup wrote state")), \
                patch.object(life, "bind_place", side_effect=AssertionError("warmup changed routes")):
            life.warm_ingress()
        self.assertEqual(state.read_bytes(), saved)
        if os.name == 'posix':
            self.assertTrue(any(key[1] == str(ROOM) for key in rr._slots))
        rec = life.record_message(ROOM, "gone", source_id="301:delete", ts=1009, dedupe_key="gone")
        fast = life._load_state(ROOM)
        with patch.dict(os.environ, PRAXIS_EVENTS_CACHE='off'):
            slow = life.rebuild_state(ROOM)
        for key in ['hot', 'dedupe', 'frontier']:
            self.assertEqual(fast[key], slow[key])
        self.assertIn(rec["id"], [x["id"] for x in fast["hot"]])

    def test_no_cursor_rare_and_disabled(self):
        day = life._EventDay()
        day.append(dict(chat_id=str(ROOM), kind='conversation_message', source='telegram',
                        source_id='11:delete', direction='in'))
        with patch.object(rr, 'read', side_effect=AssertionError("unexpected priming")):
            self.assertEqual(life._warm_revision_places([day], [(0, str(ROOM))]), 0)
            self.assertEqual(life._warm_revision_places([day, day], []), 0)
            with patch.dict(os.environ, PRAXIS_VOLATILE_ROOM_GRAPH="0"):
                self.assertEqual(life._warm_revision_places([day, day], [(0, str(ROOM))]), 0)

    def test_four_places_bounded_by_total_rows(self):
        keys = [str(102400 + i) for i in range(5)]
        for key in keys:
            life.record_message(key, "new", source_id="23", ts=1000, dedupe_key=key)
            rr.read(key, key)
        self.assertEqual([k[1] for k in rr._slots], keys[1:])
        with patch.object(rr, '_MAX_ROWS', 2):
            rr.read(keys[1], keys[1])
            self.assertLessEqual(sum(len(x.by_id) for x in rr._slots.values()), 2)
            self.assertEqual(next(reversed(rr._slots))[1], keys[1])
