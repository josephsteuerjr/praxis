"""Explicit Telegram numbers select complete current bytes, not positions or offers."""
import contextlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import memory_life as ml
import memory_provenance as mp
import telegram_routes as tr
from test_coverage_vs_current import Base, OTHER, ROOM


TOPIC = ROOM + "__topic__37"
SIBLING = ROOM + "__topic__41"


class GroupCompactStorage(Base):
    def prepare(self, start, end, wake=ROOM):
        draft = ml.group_compact_prepare(wake, start, end)
        self.assertTrue(draft["ok"], draft)
        return draft

    def publish(self, draft, text="A retained recollection.", wake=ROOM):
        result = ml.group_compact_write(wake, draft["snapshot"], text)
        self.assertTrue(result["ok"], result)
        return result

    def test_mid_interval_and_append_never_remove_its_surroundings(self):
        before = self._msg(7, "keep first")
        incoming = self._msg(8, "line 1\nline 2")
        own = ml.record_message(ROOM, "Hélène: keep my separator \xa0", actor="Hélène",
                                direction="out", source_id=11, ts=11)
        after = self._msg(13, "keep after")
        self._msg(9, "not in this room", chat=OTHER)
        with mock.patch.object(ml, "_fold_offers_read", side_effect=AssertionError):
            draft = self.prepare(8, 11)
            self.assertIsNone(draft["previous"])
            self.assertEqual((draft["total"], draft["count"], draft["remaining"]), (4, 2, 2))
            self.assertEqual([m["id"] for m in draft["messages"]], [8, 11])
            self.assertEqual([m["line"] for m in draft["messages"]], [incoming["text"], own["text"]])
            self.assertEqual(draft["messages"][1]["direction"], "out")
            tail = self._msg(14, "new after prepare")
            result = self.publish(draft)
        self.assertEqual((result["folded"], result["remaining"]), (2, 3))
        self.assertEqual(result["source_ids"], [incoming["id"], own["id"]])
        self.assertEqual([r["id"] for r in ml.rebuild_state(ROOM)["hot"]],
                         [before["id"], after["id"], tail["id"]])
        self.assertFalse(ml.group_compact_write(ROOM, draft["snapshot"], "retry")["ok"])
        self.assertEqual(len(list(ml.COMPACTS_DIR.glob("*/*.md"))), 1)

    def during_proof(self, draft, change, *, after_read=False):
        stamp = mp.publication_evidence_stamp
        calls = 0

        def inject(root):
            nonlocal calls
            calls += 1
            if calls == 2 and after_read:
                change()
            files = stamp(root)
            if calls == 1 and not after_read:
                change()
            return files

        with mock.patch.object(mp, 'publication_evidence_stamp', side_effect=inject):
            result = ml.group_compact_write(ROOM, draft['snapshot'], 'My recollection.')
        self.assertGreaterEqual(calls, 2)
        return result

    def test_foreign_append_on_either_side_of_read(self):
        for mid in (1, 2):
            row = self._msg(mid, 'local')
            draft = self.prepare(mid, mid)
            result = self.during_proof(draft, lambda: self._msg(mid, 'other', chat=OTHER),
                                       after_read=mid == 2)
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['source_ids'], [row['id']])
            self.assertTrue(mp.compact_evidence(result['compact_id'], self._evidence())['valid'])
            self.assertEqual(len(ml.rebuild_state(OTHER)['hot']), mid)
            self.assertEqual(len(list(ml.COMPACTS_DIR.glob('*/*.md'))), mid)

    def test_proof_rejects_changed_room_peer_duplicate_and_replaced_journal(self):
        self._msg(1, 'one')
        self._msg(3, 'three')
        day, = ml.EVENTS_DIR.glob('*.jsonl')

        def replace():
            copy = day.with_suffix('.copy')
            copy.write_bytes(day.read_bytes())
            copy.replace(day)

        def duplicate():
            import json
            row = json.loads(day.read_bytes().splitlines()[0])
            row['chat_id'] = OTHER
            with day.open('a', encoding='utf8') as f:
                f.write(json.dumps(row) + '\n')

        for change in (replace, lambda: self._msg(2, 'missing middle'),
                       lambda: self._edit(3, 'new', chat=TOPIC), duplicate):
            draft = self.prepare(1, 3 if change != duplicate else 2)
            result = self.during_proof(draft, change)
            self.assertFalse(result['ok'])
            self.assertEqual(result['retained_text'], 'My recollection.')
            self.assertFalse(list(ml.COMPACTS_DIR.glob('*/*.md')))

    def test_entire_previous_and_large_selection_survive_rolling_readback(self):
        seed = self._compact([self._msg(1, "seed")], summary="Earlier. " * 2000 + "Last.")
        old = ml.BASE / seed["path"]
        old_bytes = old.read_bytes()
        rows = [self._msg(i, str(i) + "Ж" * 4000 + "\nend") for i in range(2, 32)]
        draft = self.prepare(2, 31)
        self.assertEqual(draft["previous"]["recap"], "Earlier. " * 2000 + "Last.")
        self.assertEqual([m["line"] for m in draft["messages"]], [r["text"] for r in rows])
        result = self.publish(draft, "One recollection about both.")
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["merged_compact_id"], seed["id"])
        self.assertEqual(old.read_bytes(), old_bytes)
        proof = mp.compact_evidence(result["compact_id"], self._evidence())
        self.assertTrue(proof["valid"])
        self.assertEqual(len(proof["leaves"]), 31)
        self.assertIn("One recollection about both.", ml.context_summary(ROOM))
        self.assertNotIn("Earlier.", ml.context_summary(ROOM))

    def test_backfill_edit_and_delete_invalidate_without_silently_replanning(self):
        self._msg(1, "first")
        self._msg(3, "last")
        for change in (lambda: self._msg(2, "late middle"),
                       lambda: self._edit(1, "corrected"), lambda: self._delete(2)):
            draft = self.prepare(1, 3)
            change()
            failed = ml.group_compact_write(ROOM, draft["snapshot"], "retain me")
            self.assertEqual(failed["error"], "state_changed")
            self.assertEqual(failed["retained_text"], "retain me")
            self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))
        current = self.prepare(1, 3)
        self.assertEqual([m["source_id"] for m in current["messages"]], ["1:edit:1", "2:delete", "3"])
        self.assertNotIn("late middle", str(current))
        self.assertIn("corrected", current["messages"][0]["line"])
        self.assertEqual(self.publish(current)["folded"], 3)

    def test_draft_cache_gap_cannot_authorize_coverage(self):
        for mid in (1, 2, 3):
            self._msg(mid, str(mid))
        original = ml.iter_events
        modes = []

        def incomplete_cache(**kwargs):
            rows = original(**kwargs)
            modes.append(kwargs.get("strict"))
            return rows if kwargs.get("strict") else [r for r in rows if r["source_id"] != "2"]

        with mock.patch.object(ml, "iter_events", side_effect=incomplete_cache):
            draft = self.prepare(1, 3)
            self.assertEqual(draft["count"], 2)
            failure = ml.group_compact_write(ROOM, draft["snapshot"], "Incomplete.")
        self.assertEqual(modes, [False, True])
        self.assertEqual(failure["error"], "state_changed")
        self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))
        self.assertEqual(self.prepare(1, 3)["count"], 3)

    def test_two_first_drafts_then_predecessor_rewritten(self):
        self._msg(1, "one")
        self._msg(2, "two")
        first, second = self.prepare(1, 1), self.prepare(2, 2)
        result = self.publish(first)
        self.assertEqual(ml.group_compact_write(ROOM, second["snapshot"], "two")["error"],
                         "state_changed")
        second = self.prepare(2, 2)
        self.assertTrue(ml.rewrite_compact_text(result["compact_id"], "Changed", chat_id=ROOM)["ok"])
        self.assertEqual(ml.group_compact_write(ROOM, second["snapshot"], "two")["error"],
                         "previous_compact_changed")
        self.assertEqual(self.prepare(2, 2)["previous"]["recap"], "Changed")

    def test_scope_in_a_forum_despite_older_alias_bindings(self):
        ml.bind_place(ROOM, [TOPIC, SIBLING])
        tr.observe(ROOM, kind="test", forum=True, since_message_id=1, until_message_id=100)
        self._compact([self._msg(49, "other thread before", chat=SIBLING)], summary="Sibling recap")
        self._msg(50, "topic start", chat=TOPIC)
        self._msg(51, "sibling", chat=SIBLING)
        self._msg(52, "root")
        self._msg(53, "topic end", chat=TOPIC)
        draft = self.prepare(50, 53, TOPIC)
        self.assertIsNone(draft["previous"])
        snapshot = ml.epoch_snapshot(TOPIC, tape_peer=ROOM)
        self.assertEqual(list(ml.group_compact_rows(TOPIC, snapshot)), [50, 53])
        self.assertEqual([m["id"] for m in draft["messages"]], [50, 53])
        for wrong in (ROOM, SIBLING, OTHER):
            self.assertEqual(ml.group_compact_write(wrong, draft["snapshot"], "wrong")["error"],
                             "selection_mismatch")
        self.assertEqual(self.publish(draft, wake=TOPIC)["remaining"], 0)
        self.assertEqual([r["source_id"] for r in ml.rebuild_state(ROOM)["hot"]], ["51", "52"])
        self.assertEqual(self.prepare(51, 51, SIBLING)["previous"]["recap"], "Sibling recap")

    def test_forum_created_while_proving_draft(self):
        ml.bind_place(ROOM, [TOPIC, SIBLING])
        self._msg(50, 'local', chat=TOPIC)
        self._msg(51, 'peer', chat=SIBLING)
        draft = self.prepare(50, 51, TOPIC)
        check = mp.publication_drift

        def split(*args, **kwargs):
            check(*args, **kwargs)
            tr.observe(ROOM, kind='test', forum=True, since_message_id=1, until_message_id=100)

        with mock.patch.object(mp, 'publication_drift', side_effect=split):
            refusal = ml.group_compact_write(TOPIC, draft['snapshot'], 'Cannot publish this.')
        self.assertEqual(refusal['reason'], 'room_scope_changed')
        self.assertFalse(list(ml.COMPACTS_DIR.glob('*/*.md')))

    def test_shared_read_does_not_make_another_place_a_write_target(self):
        ml.bind_place(ROOM, [SIBLING])
        self._msg(51, "shared room", chat=SIBLING)
        self._msg(52, "unbound topic", chat=TOPIC)
        snapshot = ml.epoch_snapshot(TOPIC, tape_peer=ROOM, whole_topic=37)
        self.assertEqual(snapshot["shared_room"], ROOM)
        self.assertEqual(len(snapshot["hot"]), 2)
        self.assertEqual(list(ml.group_compact_rows(TOPIC, snapshot)), [52])
        self.assertFalse(ml.group_compact_prepare(TOPIC, 51, 52)["ok"])

    def test_unproven_and_non_telegram_sources_never_leave_hot(self):
        self._msg(10, "valid")
        ml.record_message(ROOM, "unrelated", source="runtime", source_id="11")
        ml.record_message(ROOM, "oversized" * 3000, source_id="12")
        self._msg(13, "also valid")
        draft = self.prepare(10, 13)
        self.assertEqual([m["id"] for m in draft["messages"]], [10, 13])
        self.assertEqual(self.publish(draft)["hot"], 2)
        self.assertCountEqual([r["source_id"] for r in ml.rebuild_state(ROOM)["hot"]], ["11", "12"])

    def test_peer_revision_outside_place_stales_prepared_source(self):
        self._msg(1, "room")
        draft = self.prepare(1, 1)
        self._edit(1, "edited via topic", chat=TOPIC)
        self.assertEqual(ml.group_compact_write(ROOM, draft["snapshot"], "old")["error"], "state_changed")
        self.assertFalse(ml.group_compact_prepare(ROOM, 1, 1)["ok"])
        self._msg(2, 'second')
        self._msg(5, 'later')
        unavailable = ml.group_compact_prepare(ROOM, 1, 4)
        self.assertEqual(unavailable['available_within'], [2, 2])
        self.assertEqual(unavailable['available_overall'], [2, 5])
        self.assertNotIn('snapshot', unavailable)

    def test_wrong_endpoints_or_draft_type_never_issue_coverage(self):
        self._msg(1, "one")
        self._msg(3, "three")
        for a, b in ((1, True), (False, 1), ("1", 1), (1, 1.0), (3, 1), (1, 2), (2, 3), (0, 1)):
            result = ml.group_compact_prepare(ROOM, a, b)
            self.assertFalse(result["ok"])
            self.assertNotIn("snapshot", result)
        self.assertFalse(ml.group_compact_prepare("123", 1, 3)["ok"])
        generic = ml.prepare_authored_fold(ROOM, source_kind="hot")
        self.assertFalse(ml.group_compact_write(ROOM, generic["selection"], "wrong")["ok"])
        draft = self.prepare(1, 1)
        self.assertFalse(ml.apply_authored_fold(ROOM, draft["snapshot"], "wrong")["ok"])
        self.assertFalse(ml.group_compact_write(ROOM, draft["snapshot"], "   ")["ok"])
        self.assertFalse(list(ml.COMPACTS_DIR.glob("*/*.md")))

    def test_two_publishers_same_snapshot_one_commit(self):
        row = self._msg(1, 'Only one recap.')
        draft = self.prepare(1, 1)
        start = threading.Barrier(2, timeout=15)

        def race(text):
            start.wait()
            return ml.group_compact_write(ROOM, draft['snapshot'], text)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, ('winner A', 'winner B')))
        committed, = [out for out in results if out['ok']]
        refused, = [out for out in results if not out['ok']]
        self.assertEqual(committed['source_ids'], [row['id']])
        self.assertEqual(refused['error'], 'state_changed')
        self.assertNotEqual(committed['recap'], refused['retained_text'])
        self.assertEqual(len(list(ml.COMPACTS_DIR.glob('*/*.md'))), 1)

    def test_link_failure_does_not_advance_desktop_cursor(self):
        self._msg(1, 'keep until linked')
        draft = self.prepare(1, 1)
        with mock.patch.object(ml.os, 'link', side_effect=PermissionError('link denied')):
            refused = ml.group_compact_write(ROOM, draft['snapshot'], 'authored')
        self.assertEqual(refused['error'], 'compact_readback_failed')
        self.assertEqual(refused['retained_text'], 'authored')
        self.assertFalse(list(ml.COMPACTS_DIR.glob('*/*.md')))
        self.assertEqual(len(ml.rebuild_state(ROOM)['hot']), 1)
        self.assertEqual(self.publish(draft, 'authored')['remaining'], 0)


class DesktopGroupStorage(Base):
    def setUp(self):
        super().setUp()
        self.archive = ml.MEM_DIR / 'groups'
        self.archive.mkdir(parents=True)
        self.revisions = {'owner_id': '91', 'blocked': set()}
        self.lock = threading.RLock()

        @contextlib.contextmanager
        def guard(account, wake):
            with self.lock:
                yield self.revisions

        self.enterContext(mock.patch.object(ml, 'botapi_archive_guard', guard))

    def message(self, mid, line, *, wake=TOPIC, account='88', outgoing=False, rev=0):
        sender = 'Hélène' if outgoing else '人'
        direction = 'out' if outgoing else 'in'
        row = dict(source='botapi', telegram_account=account, source_message_id=str(mid),
                   sender_name=sender, text=line, outgoing=outgoing,
                   source_audience=dict(chat=wake, owner_id='91', owner=False, is_dm=False))
        if rev:
            row.update(edited=True, revision=rev)
            self.revisions[str(mid)] = (rev, 0)
        with (self.archive / (wake + '.jsonl')).open('a', encoding='utf8') as f:
            f.write(json.dumps(row) + '\n')
        return ml.record_message(wake, line if outgoing else f'{sender}: {line}', actor=sender,
                                 direction=direction, source='botapi', telegram_account=account,
                                 source_id=f'{mid}:edit:{rev}' if rev else str(mid), is_dm=False,
                                 dedupe_key=f'botapi:{wake}:{mid}:{direction}:{account}',
                                 revision_order=rev, ts=1000 + mid)

    def snapshot(self, wake=TOPIC, account='88'):
        return ml.epoch_snapshot(wake, botapi_account=account, revisions=self.revisions)

    def test_account_lineage_and_all_predecessor_leaves_in_both_reads(self):
        ml.bind_place(ROOM, [TOPIC, SIBLING])
        self._msg(12, 'native', chat=TOPIC)
        self.message(12, 'other profile', account='99')
        self.message(13, 'unrelated topic', wake=SIBLING)
        first = self.message(12, 'my bytes \xa0', outgoing=True)
        last = self.message(14, 'updated', rev=4)
        draft = ml.group_compact_prepare(TOPIC, 12, 14, botapi_account='88')
        self.assertTrue(draft['ok'], draft)
        self.assertEqual([r['event_id'] for r in draft['messages']], [first['id'], last['id']])
        self.assertEqual([r['line'] for r in draft['messages']], ['my bytes \xa0', '人: updated'])
        self.assertEqual(list(ml.group_compact_rows(TOPIC, self.snapshot(), botapi_account='88',
                                                   revisions=self.revisions)), [12, 14])
        self.assertEqual(list(ml.group_compact_rows(TOPIC, ml.epoch_snapshot(TOPIC))), [12])
        for account in (None, '99'):
            failed = ml.group_compact_write(TOPIC, draft['snapshot'], 'wrong', botapi_account=account)
            self.assertEqual(failed['error'], 'selection_mismatch')
        done = ml.group_compact_write(TOPIC, draft['snapshot'], 'private recap', botapi_account='88')
        self.assertTrue(done['ok'], done)
        self.assertIn('private recap', self.snapshot()['summary'])
        for args in ({'account': '99'}, {'wake': SIBLING}):
            self.assertNotIn('private recap', self.snapshot(**args)['summary'])
        for wake, account, mid in ((TOPIC, '99', 12), (SIBLING, '88', 13), (TOPIC, None, 12)):
            fresh = ml.group_compact_prepare(wake, mid, mid, botapi_account=account)
            self.assertIsNone(fresh['previous'])
        self.message(15, 'next')
        second = ml.group_compact_prepare(TOPIC, 15, 15, botapi_account='88')
        self.assertEqual(second['previous']['recap'], 'private recap')
        self.revisions['12'] = (-1, 1)
        self.assertNotIn('private recap', self.snapshot()['summary'])
        failed = ml.group_compact_write(TOPIC, second['snapshot'], 'stale', botapi_account='88')
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['retained_text'], 'stale')

    def test_unavailable_scope_changed_archive_ambiguous_number_and_pending(self):
        self.message(1, 'first')
        token = ml.group_compact_prepare(TOPIC, 1, 1, botapi_account='88')['snapshot']
        with mock.patch.object(ml, 'botapi_archive_guard', None):
            self.assertFalse(ml.group_compact_prepare(TOPIC, 1, 1, botapi_account='88')['ok'])
            self.assertFalse(ml.group_compact_write(TOPIC, token, 'no', botapi_account='88')['ok'])
        def denied():
            self.assertFalse(ml.group_compact_prepare(TOPIC, 1, 1, botapi_account='88')['ok'])
            self.assertFalse(ml.group_compact_write(TOPIC, token, 'no', botapi_account='88')['ok'])
            self.assertFalse(list(ml.COMPACTS_DIR.glob('*/*.md')))

        for state in ((0, 1), (1, 1), (2, 0), (-1, 0)):
            self.revisions['1'] = state
            denied()
        del self.revisions['1']
        path = self.archive / (TOPIC + '.jsonl')
        old = path.read_bytes()
        for change in ({'text': 'altered'}, {'deleted': True}, {'telegram_account': '99'},
                       {'source_audience': {'owner': True}}, {'sender_name': 'Other'}):
            path.write_text(json.dumps({**json.loads(old), **change}) + '\n', encoding='utf8')
            denied()
        path.write_bytes(old + old)
        denied()
        path.write_bytes(old)
        self.assertTrue(ml.group_compact_write(TOPIC, token, 'now safe', botapi_account='88')['ok'])

    def test_real_alias_allowed_but_not_frozen_or_unbound(self):
        tr.observe(ROOM, kind='test', forum=True, since_message_id=1, until_message_id=100)
        self.message(12, 'topic')
        self.message(13, 'alias', wake=SIBLING)
        tr.observe_branches(ROOM, {41: 37})
        ml.bind_place(TOPIC, [SIBLING])
        draft = ml.group_compact_prepare(TOPIC, 12, 13, botapi_account='88')
        self.assertTrue(draft['ok'], draft)
        self.revisions['blocked'].add(SIBLING)
        self.assertFalse(ml.group_compact_write(TOPIC, draft['snapshot'], 'no', botapi_account='88')['ok'])
        self.assertFalse(ml.group_compact_prepare(TOPIC, 12, 13, botapi_account='88')['ok'])
