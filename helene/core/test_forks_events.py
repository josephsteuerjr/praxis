"""Single-process, in-memory checks against the ordinary Life and Room readers."""
import contextlib
import sqlite3
import unittest
from unittest.mock import patch

import forks_events as events
import memory_life as life
import memory_provenance as provenance
import room_revisions


GROUP = "-98765"
TOPIC = GROUP + "__topic__37"
ALIAS = GROUP + "__topic__98"
SIBLING = GROUP + "__topic__41"


def event(number, source_id, second=1, **fields):
    row = dict(schema="praxis.life.event.v1", kind="conversation_message",
               id=f"evt-20261226T0000{second:02}000000Z-{number:08x}",
               ts=f"2026-12-26T00:00:{second:02}.000Z", stream=GROUP, chat_id=GROUP,
               actor="A", direction="in", text=f"A: {number}", source="telegram",
               source_id=str(source_id), salience=2, refs=[], meta={"is_dm": False})
    return dict(row, **fields)


def at(chat, *args, **kwargs):
    return event(*args, stream=life._safe(chat), chat_id=chat, **kwargs)


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("BEGIN")
        events.init(self.db)

    def test_global_id_reservation_and_atomicity(self):
        row = event(1, 7)
        self.assertTrue(self.db.in_transaction)
        self.assertFalse(events.put(self.db, GROUP, row))
        for other in (dict(row, kind="agent_run"), row, dict(row, source_id="7:delete")):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                events.put(self.db, GROUP, other)
        self.assertEqual([row["id"]], [r["id"] for r in events.hot(self.db, GROUP)])
        self.db.execute("SAVEPOINT adding")
        self.assertEqual(events.put(self.db, GROUP, event(2, "7:delete")), {row["id"]})
        self.db.execute("ROLLBACK TO adding")
        self.assertEqual([row["id"]], [r["id"] for r in events.hot(self.db, GROUP)])
        another = event(3, 7)
        events.put(self.db, GROUP, {"kind": "agent_run", "id": another["id"]})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            events.put(self.db, GROUP, another)
        foreign = event(4, 7, dedupe_key="external", stream="123", chat_id="123")
        events.put(self.db, None, foreign)
        self.assertIsNone(events.dedupe(self.db, GROUP, "external"))
        self.assertEqual(1, len(events.hot(self.db, GROUP)))

    def test_projection_matches_epoch_and_room_after_every_append(self):
        rows = [event(1, 11, 3, dedupe_key="same"),
                event(2, 12, 4, direction="out", actor="Praxis", text="Пракс: а\u00a0",
                      meta={"is_dm": False, "logical_send": {"i": [1]}}),
                event(3, "11:edit:v", 5, meta={"revision_order": 10}),
                event(4, "11:edit:v", 5, meta={"revision_order": 9}, dedupe_key="same"),
                event(5, "11:edit:v", 5, meta={"revision_order": 10,
                                             "observed_at": "2026-12-26T00:00:06.000Z"}),
                event(6, "11:edit:late", 2, dedupe_key="same"),
                event(7, "11:delete", 1, text="gone"),
                event(8, "11:edit:new", 6),
                event(9, "11:delete", 1, text="gone"),
                event(10, 11, source="runtime", direction="internal", actor="Praxis"),
                event(11, 11, meta={})]  # unmarked historical ID, not Telegram evidence
        previous = set()
        with contextlib.ExitStack() as stack:
            for name, value in (("place_key", GROUP), ("_state_write_guard", contextlib.nullcontext()),
                                ("_member_keys", [GROUP]), ("_both_graphs", ({}, {}, None)),
                                ("_load_state", {})):
                stack.enter_context(patch.object(life, name, return_value=value))
            for n, row in enumerate(rows, 1):
                ordered = sorted(rows[:n], key=lambda item: (item["ts"], item["id"]))
                expected = set(provenance.current_conversation_event_ids(ordered))
                self.assertEqual(previous - expected, events.put(self.db, GROUP, row))
                previous = expected
                with patch.object(life, "iter_events", return_value=ordered):
                    plain = life.epoch_snapshot(GROUP)
                hot = events.hot(self.db, GROUP)
                self.assertEqual(plain["hot"], hot)
                covered, current, buckets = events.joins(self.db, GROUP, GROUP, hot, [])
                self.assertEqual([], covered)
                self.assertEqual(plain["current_event_ids"], current)
                self.assertEqual(room_revisions.Room(GROUP).extend(ordered, building=True).joins(),
                                 buckets)
        self.assertEqual(rows[3], events.dedupe(self.db, GROUP, "same"))
        detached = next(r for r in hot if r["id"] == rows[1]["id"])
        detached["meta"]["logical_send"]["i"].clear()
        self.assertEqual(plain["hot"], events.hot(self.db, GROUP))

    def test_only_requested_lineages_including_cold_losing_edits(self):
        rows = [event(1, 1), event(2, "1:delete"), event(3, 2), event(4, 3)]
        for row in rows:
            events.put(self.db, GROUP, row)
        self.db.execute("UPDATE ev SET covered=1 WHERE current=1 AND mid IN (1,2)")
        hot = events.hot(self.db, GROUP)
        self.assertEqual([rows[3]["id"]], [r["id"] for r in hot])
        pending = [{"gap": "bad"}, {"row": {"message_id": 1, "topic_id": 5}},
                   {"row": {"message_id": 1}}]
        covered, current, buckets = events.joins(self.db, GROUP, GROUP, hot, pending)
        self.assertEqual([rows[1]["id"]], covered)
        self.assertEqual([rows[1]["id"], rows[3]["id"]], current)
        self.assertEqual(room_revisions.Room(GROUP).extend([*rows[:2], rows[3]], building=True).joins(),
                         buckets)
        self.assertEqual({rows[2]["id"]}, events.put(self.db, GROUP, event(5, "2:edit:x", 2)))
        self.assertEqual(["3", "2:edit:x"], [r["source_id"] for r in events.hot(self.db, GROUP)])

    def test_unsupported_identity_scope_and_disagreeing_elections(self):
        for row in (event(1, 1, text=""), event(1, 2**64),
                    event(1, 1, chat_id=GROUP + "__topic__8")):
            with self.assertRaises(ValueError):
                events.put(self.db, GROUP, row)
        events.put(self.db, GROUP, event(2, 1))
        with self.assertRaisesRegex(ValueError, "revision order"):
            events.put(self.db, GROUP, event(1, 1))
        with self.assertRaises(ValueError):
            events.joins(self.db, GROUP, -123, [], [])
        with self.assertRaises(ValueError):
            events.joins(self.db, GROUP, GROUP, [], [
                {"row": {"message_id": 1, "life_source": {"source_id": "2:delete"}}}])

    def test_tiny_selected_cut_does_not_read_cold_history(self):
        # A scan of even one index exceeds this instruction budget. Cold bodies
        # are deliberately unreadable: no cold event may be decoded by accident.
        self.db.executemany("""INSERT INTO ev VALUES(?,?,?,?,1,'not json',1,1,?,0,NULL)""",
                            ((str(i), GROUP, GROUP, i, str(i)) for i in range(1, 5001)))
        last = event(5010, 5010, dedupe_key="last")
        self.db.execute("ANALYZE")
        self.db.set_progress_handler(lambda: 1, 8000)
        try:
            events.put(self.db, GROUP, last)
            hot = events.hot(self.db, GROUP)
            self.assertEqual([last["id"]], events.joins(self.db, GROUP, GROUP, hot, [])[1])
            self.assertEqual(last, events.dedupe(self.db, GROUP, "last"))
        finally:
            self.db.set_progress_handler(None, 0)

    def test_large_batch(self):
        for i in range(1, 521):
            events.put(self.db, GROUP, event(i, i))
        self.db.execute("UPDATE ev SET covered=1")
        pending = [{"row": {"message_id": i}} for i in range(1, 521)]
        covered, current, buckets = events.joins(self.db, GROUP, GROUP, [], pending)
        self.assertEqual(520, len(covered))
        self.assertEqual(covered, current)
        self.assertEqual(set(range(1, 521)), set(buckets[2]))
        self.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        self.assertEqual((covered, current, buckets), events.joins(
            self.db, TOPIC, GROUP, [], pending, shared_room=GROUP))

    def test_general_topic_alias_dm_and_non_telegram_do_not_collide(self):
        # Equal dedupe strings across unrelated places must never cross scopes.
        bound = {ALIAS: TOPIC}
        events.validate_bindings(bound)
        rows = [at(GROUP, 1, 1), at(TOPIC, 2, 2), at(ALIAS, 3, 3), at(SIBLING, 4, 4),
                at('123', 5, 2, meta={'is_dm': True}),
                at('mail:inbox', 6, '2:delete', source='mail'),
                at('mail:inbox', 7, '2:delete', source='mail'),
                at('123', 8, '2:edit:late', 3, meta={'is_dm': True})]
        for row in rows:
            row['dedupe_key'] = 'same'
            chat = row['chat_id']
            events.put(self.db, bound.get(chat, chat), row)
        for place, indices in ((GROUP, [0]), (TOPIC, [1, 2]), (SIBLING, [3]),
                               ('123', [7]), ('mail:inbox', [5, 6])):
            self.assertEqual([r['id'] for r in events.hot(self.db, place)],
                             [rows[i]['id'] for i in indices])
            self.assertEqual(events.dedupe(self.db, place, 'same'), rows[indices[-1]])
        self.assertEqual([TOPIC, ALIAS], [r['chat'] for r in events.hot(self.db, TOPIC)])
        self.assertFalse(events.hot(self.db, ALIAS))  # no second cursor under alias
        self.assertEqual([], self.db.execute(
            'SELECT id FROM ev WHERE place=? AND mid IS NOT NULL', ('mail:inbox',)).fetchall())

    def test_peer_wide_invalidation_but_place_local_join(self):
        first = at(GROUP, 1, 13, 1)
        newer = at(TOPIC, 2, '13:edit:a', 5)
        late = at(ALIAS, 3, '13:edit:b', 2)
        other = at('-888', 4, 13, 6)
        for row in [first, other]:
            events.put(self.db, row['chat_id'], row)
        self.db.execute('UPDATE ev SET covered=1 WHERE id=?', (first['id'],))
        self.assertEqual({first['id']}, events.put(self.db, TOPIC, newer))
        self.assertFalse(events.put(self.db, GROUP, late))
        self.assertFalse(events.hot(self.db, GROUP))
        self.assertEqual([other['id']], [r['id'] for r in events.hot(self.db, '-888')])
        wanted = [{'row': {'message_id': 13, 'peer_id': GROUP}}]
        covered, current, (exact, _, lineage, _) = events.joins(self.db, GROUP, GROUP, [], wanted)
        self.assertEqual([first['id']], covered)
        self.assertFalse(current)
        self.assertFalse(lineage)
        self.assertEqual({first['id'], late['id']}, {eid for ids in exact.values() for eid in ids})
        self.assertNotIn(newer['text'], str(exact))
        self.assertEqual([newer['id']], [r['id'] for r in events.hot(self.db, TOPIC)])
        tombstone = at(ALIAS, 5, '13:delete', 1)
        self.assertEqual({newer['id']}, events.put(self.db, GROUP, tombstone))
        self.assertFalse(events.hot(self.db, TOPIC))
        self.assertEqual([tombstone['id']], [r['id'] for r in events.hot(self.db, GROUP)])

    def test_whole_room_joins_merge_in_source_order_without_importing_sibling(self):
        rows = [at(TOPIC, 1, 22, 2), at(ALIAS, 2, 23, 1), at(GROUP, 3, 25, 4),
                at(ALIAS, 4, '22:edit:c', 5), at(TOPIC, 5, '23:delete', 3)]
        for row in rows:
            events.put(self.db, GROUP if row['chat_id'] == ALIAS else row['chat_id'], row)
        events.put(self.db, SIBLING, at(SIBLING, 6, 24, 2))
        ordered = sorted(rows, key=lambda r: (r['ts'], r['id']))
        expected = room_revisions.Room(GROUP).extend(ordered, building=True)
        hot = events.hot(self.db, TOPIC, shared_room=GROUP)
        self.assertEqual([r['id'] for r in expected.uncovered(set())], [r['id'] for r in hot])
        actual = events.joins(self.db, TOPIC, GROUP, hot, [{'row': {'message_id': 24}}],
                              shared_room=GROUP)
        self.assertEqual(([], sorted(expected.current), expected.joins()), actual)
        self.assertEqual([rows[4]['id']], [r['id'] for r in events.hot(self.db, TOPIC)])

    def test_oversize_is_visible_not_presented_as_proof(self):
        old = event(1, 1)
        events.put(self.db, GROUP, old)
        new = event(2, '1:edit:big', 2, text='Я' * 20_001)
        self.assertEqual({old['id']}, events.put(self.db, GROUP, new))
        item, = events.hot(self.db, GROUP)
        self.assertTrue(item['unprovable'])
        self.assertEqual(item['line'], new['text'])
        self.assertFalse(self.db.execute(
            'SELECT id FROM ev WHERE place=? AND current=1 AND unprovable=0', (GROUP,)).fetchall())
        with self.assertRaises(ValueError):
            events.put(self.db, GROUP, event(3, 3, text=' ' * 20_001))

    def test_ambiguous_bindings_and_foreign_scopes_are_rejected(self):
        events.validate_bindings({ALIAS: GROUP, SIBLING: TOPIC})
        for mapping in ([TOPIC], {TOPIC: '-888'}, {TOPIC: TOPIC}, {GROUP: TOPIC},
                        {TOPIC: ALIAS, ALIAS: GROUP}, {TOPIC: ALIAS, ALIAS: TOPIC},
                        {GROUP + '__topic__0': GROUP}, {GROUP + '__topic__01': GROUP},
                        {GROUP + '__topic__1__topic__5': GROUP}, {'77__topic__2': '77'}):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                events.validate_bindings(mapping)
        with self.assertRaises(ValueError):
            events.put(self.db, GROUP, at('-888', 1, 1))
        with self.assertRaises(ValueError):
            events.hot(self.db, TOPIC, shared_room='-888')
        with self.assertRaises(ValueError):
            events.joins(self.db, TOPIC, GROUP, [], [{'row': {'peer_id': '-888', 'message_id': 1}}])

    def test_winner_lookup_and_shared_join_ignore_cold_unrelated_topics(self):
        self.db.executemany("INSERT INTO ev VALUES(?,?,?,?,1,'not json',1,1,?,0,NULL)",
                            ((str(i), SIBLING, SIBLING, i, str(i)) for i in range(1, 5001)))
        original = at(ALIAS, 5001, 5001)
        events.put(self.db, GROUP, original)
        self.db.execute('ANALYZE')
        self.db.set_progress_handler(lambda: 1, 8000)
        try:
            edit = at(TOPIC, 5002, '5001:edit:now', 2)
            self.assertEqual({original['id']}, events.put(self.db, TOPIC, edit))
            hot = events.hot(self.db, TOPIC, shared_room=GROUP)
            self.assertEqual([edit['id']], events.joins(
                self.db, TOPIC, GROUP, hot, [{'row': {'message_id': 1}}], shared_room=GROUP)[1])
        finally:
            self.db.set_progress_handler(None, 0)
