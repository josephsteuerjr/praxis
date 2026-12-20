"""Two addresses for one place before its pass: none is lost, none mixes (30.11.2026).

Until 30.11 a second address overwrote the first one while the place waited for its
pass (cooldown, the one mind being busy, a queued moderation review). The message
stayed in the room tape but stopped being an address: its speaker, kind and — for
the owner — its authority were gone. The canary counted 63 such cases in a week.

Now the newest address anchors the pending wake and the earlier ones travel inside
it to the model. The owner's address and somebody else's never share a pass.

Run with: python praxis_test.py test_group_wake_coalesce_3011 -v
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import tempfile
import time
import unittest
from collections import defaultdict, deque
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import addressed_replies as receipts
import canary
import media
import perception
from core import notices as core_notices
from test_group_wake_snapshot import runner, agent, _Client, _no_compact

PLACE = "-900__topic__3"
NEIGHBOUR = "-900__topic__4"
PASS_CHAT = "-902"


def _photo(mid, chat=PLACE):
    return media.MediaRef(kind="image", path=Path(f"/sandbox/photo{mid}.png"),
                          mime="image/png", size=1, chat_id=chat, message_id=mid,
                          scope="group")


def _event(mid, *, owner=False, speaker="Алиса", kind="mention", text=None, ts=None,
           media=(), repair=(), known=True, chat=PLACE):
    """One addressed message as the runner freezes it at intake."""
    text = f"вопрос #{mid}" if text is None else text
    wake = runner.GroupWake(
        message_id=mid, message_ts=float(1000 + mid) if ts is None else float(ts),
        kind=kind, speaker=speaker, sender_id=7 if owner else 100 + mid,
        owner=owner, known=known, family=False,
        context_snapshot=f"лента до #{mid}",
        reply_targets_snapshot=((mid, speaker, text[:60]),),
        media_snapshot=tuple(media), addressed=True, query=text, inbound_text=text)
    return replace(wake, epoch_repair_ids=tuple(repair)) if repair else wake


def _ids(events):
    return [event.message_id for event in events]


class _EditedEvent:
    is_private = False
    chat_id = int(PASS_CHAT)
    sender_id = 110
    chat = None
    out = False

    def __init__(self, mid, text):
        self.message = SimpleNamespace(
            id=mid, message=text, out=False, reply_to=None, reply_to_msg_id=None,
            date=dt.datetime(2026, 11, 30, 21, 0, tzinfo=dt.timezone.utc),
            edit_date=dt.datetime(2026, 11, 30, 22, 0, tzinfo=dt.timezone.utc),
        )
        self.sender = SimpleNamespace(
            id=self.sender_id, first_name="Алиса", last_name="Нов",
            username=None, usernames=(), is_self=False,
        )

    async def get_sender(self):
        return self.sender


class _Registries:
    """The two pending-wake registries and the receipts journal, on a temporary base."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        policy = self.root / "memory/policies/addressed-replies.json"
        policy.parent.mkdir(parents=True)
        policy.write_text('{"enabled": true}', encoding="utf-8")
        self.slot, self.waiting = {}, {}
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(receipts, "BASE", self.root))
        self.stack.enter_context(patch.object(runner, "_group_wakes", self.slot))
        self.stack.enter_context(patch.object(runner, "_group_wakes_waiting", self.waiting))
        self.stack.enter_context(patch.object(runner, "_group_wakes_consumed", {}))
        self.stack.enter_context(patch.object(runner, "_active_addressed_inboxes", {}))
        self.stack.enter_context(patch.object(perception, "SKIPS_PATH",
                                              self.root / "memory/.state/perception_skips.jsonl"))
        perception._LAST_SKIP.clear()
        self.addCleanup(perception._LAST_SKIP.clear)

    def put(self, wake, chat=PLACE):
        return runner._install_group_wake(chat, wake)

    def journal(self):
        now = dt.datetime.now(dt.timezone.utc).timestamp() + 3600.0
        return (canary.dropped_addresses(self.root, hours=24, now=now),
                canary.coalesced_addresses(self.root, hours=24, now=now))


class Place(_Registries, unittest.TestCase):
    """The pending wake of one place while no pass runs there."""

    # ── addresses of one authority ────────────────────────────────────────────

    def test_earlier_addresses_ride_with_the_newest_one(self):
        self.assertTrue(self.put(_event(10, speaker="Алиса", kind="mention")))
        self.assertTrue(self.put(_event(11, speaker="Боб", kind="reply")))
        self.assertTrue(self.put(_event(12, speaker="Вера", kind="mention+reply")))
        wake = self.slot[PLACE]
        self.assertEqual(wake.message_id, 12, "новое обращение держит проход")
        self.assertEqual(_ids(wake.also_addressed), [10, 11], "ранние едут внутри, по порядку")
        self.assertEqual([(e.speaker, e.kind, e.sender_id, e.owner, e.inbound_text)
                          for e in wake.also_addressed],
                         [("Алиса", "mention", 110, False, "вопрос #10"),
                          ("Боб", "reply", 111, False, "вопрос #11")],
                         "у каждого остаются свои id, автор, вид и власть")
        self.assertEqual(wake.inbound_text, "вопрос #12", "якорь — сам, не смесь")
        self.assertNotIn(PLACE, self.waiting, "одна власть — один проход, ждать некому")
        drops, joined = self.journal()
        self.assertEqual((drops["drops"], drops["owner_lost"]), (0, 0))
        self.assertEqual((joined["carried"], joined["waiting"]), (2, 0))

    def test_an_address_older_than_the_pending_one_still_rides_with_it(self):
        self.assertTrue(self.put(_event(12)))
        self.assertTrue(self.put(_event(11)))
        wake = self.slot[PLACE]
        self.assertEqual(wake.message_id, 12, "самое позднее остаётся якорем")
        self.assertEqual(_ids(wake.also_addressed), [11])

    def test_the_same_address_frozen_again_keeps_what_waited_with_it(self):
        self.put(_event(10))
        self.put(_event(11))
        self.assertTrue(self.put(_event(11, text="вопрос #11 (обновлённый снимок)")))
        wake = self.slot[PLACE]
        self.assertEqual((wake.message_id, wake.inbound_text),
                         (11, "вопрос #11 (обновлённый снимок)"), "якорь — новый снимок")
        self.assertEqual(_ids(wake.also_addressed), [10], "а ждавшее с ним никуда не делось")

    def test_a_message_is_carried_once_however_often_it_comes_back(self):
        for wake in (_event(10), _event(11), _event(10), _event(11)):
            self.assertTrue(self.put(wake))
        wake = self.slot[PLACE]
        self.assertEqual(wake.message_id, 11)
        self.assertEqual(_ids(wake.also_addressed), [10], "повторная доставка не дублирует")

    def test_an_ambient_message_never_moves_an_address_or_its_carried(self):
        self.put(_event(10))
        self.put(_event(11))
        before = self.slot[PLACE]
        self.assertFalse(self.put(replace(_event(12), addressed=False, kind="ambient")))
        self.assertIs(self.slot[PLACE], before)
        self.assertEqual(_ids(before.also_addressed), [10])

    def test_an_address_takes_the_place_from_an_ambient_wake(self):
        self.assertTrue(self.put(replace(_event(10), addressed=False, kind="ambient")))
        addressed = _event(11)
        self.assertTrue(self.put(addressed))
        self.assertIs(self.slot[PLACE], addressed)
        self.assertEqual(addressed.also_addressed, ())

    def test_media_and_repair_refs_of_every_event_are_kept(self):
        self.put(_event(10, media=(_photo(10),), repair=("q-10",)))
        self.put(_event(11, media=(_photo(11),), repair=("q-11",)))
        wake = self.slot[PLACE]
        self.assertEqual({ref.message_id for ref in wake.media_snapshot}, {10, 11},
                         "медиа раннего обращения едет в тот же кадр")
        self.assertEqual(wake.epoch_repair_ids, ("q-11", "q-10"),
                         "отложенные допуски каждого события усыновляются одним ходом")
        self.assertEqual(wake.also_addressed[0].media_snapshot, (_photo(10),),
                         "у события остаётся и его собственный снимок")

    def test_an_address_already_answered_is_not_woken_nor_carried(self):
        self.assertTrue(receipts.record(PLACE, 500, delivery_key="run:r:1",
                                        observed_message_ids=[10]))
        self.assertFalse(self.put(_event(10)), "на уже отвеченное не будим повторно")
        self.assertTrue(self.put(_event(11)))
        self.assertFalse(self.put(_event(10)), "и повторно не будим")
        self.assertEqual(_ids(self.slot[PLACE].also_addressed), [], "ответленное не едет")

    def test_parallel_topics_never_mix(self):
        self.put(_event(10, chat=PLACE), chat=PLACE)
        self.put(_event(11, chat=NEIGHBOUR), chat=NEIGHBOUR)
        self.assertEqual((self.slot[PLACE].message_id, self.slot[NEIGHBOUR].message_id), (10, 11))
        self.assertEqual(self.slot[PLACE].also_addressed, ())
        self.assertEqual(self.slot[NEIGHBOUR].also_addressed, ())
        self.put(_event(20, owner=True, speaker="Егор", chat=PLACE), chat=PLACE)
        self.put(_event(21, speaker="Коля", chat=NEIGHBOUR), chat=NEIGHBOUR)
        self.assertTrue(self.slot[PLACE].owner)
        self.assertEqual(self.slot[PLACE].also_addressed, (), "чужое обращение не едет с владельцем")
        self.assertEqual(self.waiting[PLACE].message_id, 10, "оно ждёт своего прохода в своей теме")
        self.assertNotIn(NEIGHBOUR, self.waiting,
                         "обращение Егора в одной теме не задерживает чужую в другой")
        self.assertFalse(self.slot[NEIGHBOUR].owner)
        self.assertEqual(self.slot[NEIGHBOUR].message_id, 21)
        self.assertEqual(_ids(self.slot[NEIGHBOUR].also_addressed), [11])

    # ── the owner and somebody else ──────────────────────────────────────────

    def test_the_owners_address_keeps_the_pass_and_the_other_one_waits(self):
        owner = _event(20, owner=True, speaker="Егор")
        self.put(owner)
        self.assertTrue(self.put(_event(21, speaker="Коля")))
        self.assertIs(self.slot[PLACE], owner, "обращение владельца не вытесняется")
        self.assertEqual(self.waiting[PLACE].message_id, 21)
        self.assertFalse(self.waiting[PLACE].owner, "чужое обращение не получает его власть")
        self.put(_event(22, speaker="Вера"))
        self.assertEqual(self.waiting[PLACE].message_id, 22, "ждущие склеиваются между собой")
        self.assertEqual(_ids(self.waiting[PLACE].also_addressed), [21])
        self.assertIs(self.slot[PLACE], owner)
        drops, joined = self.journal()
        self.assertEqual((drops["drops"], drops["owner_lost"]), (0, 0),
                         "полномочия Егора больше не теряются")
        self.assertEqual((joined["carried"], joined["waiting"]), (0, 2),
                         "одно обращение Коле, одно Вере — оба ждут своего прохода")

    def test_the_owners_address_takes_the_pass_and_the_other_one_waits(self):
        self.put(_event(20, speaker="Коля"))
        owner = _event(21, owner=True, speaker="Егор")
        self.assertTrue(self.put(owner))
        self.assertIs(self.slot[PLACE], owner, "обращение владельца идёт первым")
        self.assertEqual(self.waiting[PLACE].message_id, 20,
                         "раннее чужое обращение ждёт своего прохода")
        self.assertFalse(self.waiting[PLACE].owner)
        self.put(_event(22, speaker="Вера"))
        self.assertEqual(self.waiting[PLACE].message_id, 22)
        self.assertEqual(_ids(self.waiting[PLACE].also_addressed), [20])
        self.assertIs(self.slot[PLACE], owner)

    def test_two_addresses_of_the_owner_share_one_owner_pass(self):
        self.put(_event(20, owner=True, speaker="Егор"))
        self.put(_event(21, owner=True, speaker="Егор"))
        self.assertTrue(self.slot[PLACE].owner)
        self.assertEqual(_ids(self.slot[PLACE].also_addressed), [20])
        self.assertTrue(all(event.owner for event in self.slot[PLACE].also_addressed))
        self.assertNotIn(PLACE, self.waiting)

    def test_a_pass_never_carries_two_authorities(self):
        self.put(_event(20, speaker="Коля"))
        self.put(_event(21, owner=True, speaker="Егор"))
        self.put(_event(22, speaker="Вера"))
        self.put(_event(23, owner=True, speaker="Егор"))
        for wake in (self.slot[PLACE], self.waiting[PLACE]):
            authorities = {wake.owner} | {event.owner for event in wake.also_addressed}
            self.assertEqual(len(authorities), 1, "один проход — одна власть")
        self.assertEqual((self.slot[PLACE].message_id, _ids(self.slot[PLACE].also_addressed)),
                         (23, [21]))
        self.assertEqual((self.waiting[PLACE].message_id, _ids(self.waiting[PLACE].also_addressed)),
                         (22, [20]))
        # Последняя черта: даже собранные в одну связку напрямую, две власти не поедут вместе.
        with self.assertLogs(runner.log, level="ERROR") as heard:
            joined = runner._join_wake(PLACE, (_event(10, speaker="Коля"),
                                               _event(11, owner=True, speaker="Егор")))
        self.assertEqual((joined.message_id, joined.also_addressed), (11, ()))
        self.assertIn("разные власти", heard.output[0])

    def test_waiting_addresses_keep_their_own_media_and_repair_refs(self):
        self.put(_event(20, speaker="Коля", media=(_photo(20),), repair=("q-20",)))
        owner = _event(21, owner=True, speaker="Егор", media=(_photo(21),), repair=("q-21",))
        self.put(owner)
        self.assertEqual(self.waiting[PLACE].media_snapshot, (_photo(20),))
        self.assertEqual(self.waiting[PLACE].epoch_repair_ids, ("q-20",))
        self.assertEqual({ref.message_id for ref in owner.media_snapshot}, {21},
                         "медиа чужого обращения не едет в проход владельца")
        self.assertEqual(owner.epoch_repair_ids, ("q-21",))

    def test_an_address_no_live_turn_read_keeps_its_mark_however_it_travels(self):
        """Метка «живой ход не прочитал» защищает адрес от чужого старого покрытия.

        Расписка доставленного ответа покрывает всё до фронтира прочитанных id; адрес,
        который живой ход в руках не держал, метка из-под фронтира выводит. Метка
        принадлежит самому адресу: склейка и ожидание за владельцем её не стирают."""
        unread = replace(_event(19), unread_during_turn=True)  # пришло во время живого хода
        self.slot[PLACE] = unread
        self.put(_event(20))
        rider = self.slot[PLACE].also_addressed[0]
        self.assertEqual((rider.message_id, rider.unread_during_turn), (19, True),
                         "метка едет вместе с адресом")
        self.put(_event(21, owner=True, speaker="Егор"))
        rider = self.waiting[PLACE].also_addressed[0]
        self.assertEqual((rider.message_id, rider.unread_during_turn), (19, True),
                         "и через ожидание отдельного прохода")
        with patch.object(runner.addressed_replies, "covered",
                          side_effect=lambda chat, mid: mid == 19):
            self.assertFalse(runner._wake_covered(PLACE, rider), "не показанное не считается отвеченным")
            self.put(_event(22, speaker="Вера"))
            self.assertEqual(_ids(self.waiting[PLACE].also_addressed), [19, 20],
                             "при новой склейке адрес не выпал")
            # Контроль: без метки та же склейка честно сняла бы его как отвеченное.
            self.waiting[PLACE] = replace(
                self.waiting[PLACE],
                also_addressed=tuple(replace(event, unread_during_turn=False)
                                     for event in self.waiting[PLACE].also_addressed))
            self.put(_event(23, speaker="Глеб"))
            self.assertEqual(_ids(self.waiting[PLACE].also_addressed), [20, 22])

    def test_an_address_a_live_turn_left_behind_joins_the_waiting_ones(self):
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Коля"))
        self.slot.clear()  # обращение владельца отработано и снято
        # Пока шёл чужой ход, пришло ещё одно: ход его не прочитал и оставил в месте.
        self.slot[PLACE] = replace(_event(32, speaker="Вера"), unread_during_turn=True)
        admitted = runner._admit_waiting_wake(PLACE)
        self.assertEqual((admitted.message_id, _ids(admitted.also_addressed)), (32, [31]),
                         "одно место — один проход для обеих")
        self.assertTrue(admitted.unread_during_turn, "метка якоря при нём и осталась")
        self.assertNotIn(PLACE, self.waiting)
        _drops, joined = self.journal()
        self.assertEqual((joined["carried"], joined["waiting"]), (1, 1),
                         "Коля ждал, а потом поехал с Верой — две честные строки")

    def test_a_later_freeze_of_the_same_message_wins_inside_the_bundle(self):
        self.put(_event(10))
        self.put(_event(11))
        self.assertTrue(self.put(_event(10, text="вопрос #10 (снят заново)")))
        wake = self.slot[PLACE]
        self.assertEqual((wake.message_id, _ids(wake.also_addressed)), (11, [10]),
                         "одно вхождение на сообщение")
        self.assertEqual(wake.also_addressed[0].inbound_text, "вопрос #10 (снят заново)")

    def test_the_same_address_frozen_again_keeps_the_mark_of_an_unread_address(self):
        self.slot[PLACE] = replace(_event(20), unread_during_turn=True)
        self.assertTrue(self.put(_event(20, text="вопрос #20 (снят заново)")))
        with patch.object(runner.addressed_replies, "covered", return_value=True):
            self.assertFalse(runner._wake_covered(PLACE, self.slot[PLACE]),
                             "тот же адрес, всё ещё никем не прочитанный")

    def test_maintenance_rearm_keeps_the_addresses_that_travel_together(self):
        """Пакет починки эпохи перевзводит ожидание: ехавшие вместе не рассыпаются."""
        self.put(_event(10, media=(_photo(10),), repair=("q-10",)))
        self.put(_event(11, media=(_photo(11),), repair=("q-11",)))
        current = self.slot[PLACE]
        self.assertTrue(self.put(replace(current, epoch_repair_ids=current.epoch_repair_ids + ("q-b",))))
        wake = self.slot[PLACE]
        self.assertEqual((wake.message_id, _ids(wake.also_addressed)), (11, [10]))
        self.assertEqual(wake.epoch_repair_ids, ("q-11", "q-10", "q-b"))
        self.assertEqual({ref.message_id for ref in wake.media_snapshot}, {10, 11})
        # …или заводит более позднее удержанное обращение: ранние едут уже с ним.
        newer = replace(_event(12, repair=("q-12",)), epoch_repair_ids=("q-12", "q-b"))
        self.assertTrue(self.put(newer))
        wake = self.slot[PLACE]
        self.assertEqual((wake.message_id, _ids(wake.also_addressed)), (12, [10, 11]))
        self.assertEqual(sorted(wake.epoch_repair_ids), ["q-10", "q-11", "q-12", "q-b"])

    # ── restart, receipts ────────────────────────────────────────────────────

    def test_after_a_restart_the_same_messages_coalesce_again_without_duplicates(self):
        self.put(_event(10))
        self.put(_event(11))
        # The registries live in the process: a restart empties them. Should Telegram
        # deliver both messages again (catch-up, replay), they coalesce once more.
        self.slot.clear()
        self.waiting.clear()
        self.put(_event(10))
        self.put(_event(11))
        wake = self.slot[PLACE]
        self.assertEqual((wake.message_id, _ids(wake.also_addressed)), (11, [10]))
        drops, _joined = self.journal()
        self.assertEqual(drops["drops"], 0)

    def test_every_kept_address_stays_in_the_durable_notices_until_its_pass_begins(self):
        state = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", state):
            for mid in (20, 21):
                core_notices.note_incoming(kind="mention", chat_id=PLACE, chat_title="room",
                                           who=f"Алиса{mid}", message_id=mid,
                                           gist=f"вопрос #{mid}", private=False,
                                           ts=time.time() + mid / 100.0)
            self.put(_event(20))
            self.put(_event(21))
            self.assertEqual(len(core_notices.pending()), 2,
                             "склейка не трогает накопитель: после рестарта оба обращения видны")
            core_notices.clear_chat(PLACE)  # what the pass of this place does when it begins
            self.assertEqual(core_notices.pending(), [])

    def test_journal_shows_what_happened_to_each_address(self):
        self.put(_event(10, speaker="Алиса"))
        self.put(_event(11, speaker="Боб"))
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Вера"))
        rows = perception.recent_skips(50)
        carried = [r for r in rows if (r.get("meta") or {}).get("carried") == "addressed"]
        waiting = [r for r in rows if (r.get("meta") or {}).get("waiting") == "addressed"]
        self.assertEqual(len(carried), 1, "одно обращение поехало с Бобом")
        self.assertIn("#10", carried[0]["detail"])
        self.assertIn("Алиса", carried[0]["detail"])
        self.assertIn("#11", carried[0]["detail"])
        self.assertEqual(len(waiting), 3, "Боб, Алиса и Вера ждут — по строке на каждого")
        self.assertTrue(all("#30" in row["detail"] for row in waiting),
                        "в каждой строке названо обращение владельца")
        who = sorted(row["detail"].split("#")[1].split(" ")[0] for row in waiting)
        self.assertEqual(who, ["10", "11", "31"])
        # Алиса сначала ехала с Бобом, а с приходом Егора оба стали ждать: обе строки — правда.
        self.assertFalse([r for r in rows if (r.get("meta") or {}).get("dropped")])

    def test_report_tells_carried_and_waiting_apart_from_drops(self):
        text = canary.report(self.root, hours=24)
        self.assertIn("Вытесненные обращения за 24 ч: 0", text)
        self.assertNotIn("склеены в общий проход", text)
        self.put(_event(10))
        self.put(_event(11))
        text = canary.report(self.root, hours=24)
        self.assertIn("Вытесненные обращения за 24 ч: 0", text)
        self.assertIn("склеены в общий проход — 1;", text)
        self.assertIn("ждали отдельного прохода за обращением владельца — 0", text)
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Вера"))
        text = canary.report(self.root, hours=24)
        self.assertIn("Вытесненные обращения за 24 ч: 0", text)
        self.assertIn("склеены в общий проход — 1;", text)
        self.assertIn("ждали отдельного прохода за обращением владельца — 3", text)

    def test_old_dropped_records_are_still_counted_as_drops(self):
        """Журнал до 30.11 остаётся читаемым: прежние потери не превращаются в ноль задним числом."""
        perception.note_skip("group_wake", "отложила", chat_id=PLACE,
                            detail="обращение #5 (mention, GR) вытеснено #6 до прохода",
                            meta={"dropped": "addressed", "owner_lost": "1"})
        drops, joined = self.journal()
        self.assertEqual((drops["drops"], drops["owner_lost"]), (1, 1))
        self.assertEqual((joined["carried"], joined["waiting"]), (0, 0))

    def test_skip_meta_keeps_the_new_provenance_and_nothing_else(self):
        self.assertEqual(perception._skip_meta({"carried": "addressed", "waiting": "addressed",
                                               "dropped": "addressed", "junk": "x"}),
                         {"carried": "addressed", "waiting": "addressed", "dropped": "addressed"})

    def test_delete_before_first_provider_call_removes_opening_address(self):
        passenger = _event(10)
        anchor = _event(11)
        inbox = runner._ActiveAddressedInbox(PLACE, anchor, opening=(passenger,))
        inbox.revise(10, deleted=True)
        self.assertIsNone(inbox.take())
        with self.assertRaisesRegex(RuntimeError, "addressed input changed"):
            inbox.presented()
        self.assertEqual(inbox.read_ids(), [])

    def test_revision_after_take_invalidates_the_prepared_provider_request(self):
        anchor = _event(11)
        passenger = _event(10)
        inbox = runner._ActiveAddressedInbox(PLACE, anchor, opening=(passenger,))
        self.assertIn("message_id=10;", inbox.take())
        inbox.revise(10, query="edited before send")
        with self.assertRaisesRegex(RuntimeError, "addressed input changed"):
            inbox.presented()
        self.assertEqual(inbox.read_ids(), [])

    def test_deleted_attachment_invalidates_the_prepared_provider_request(self):
        anchor = _event(11, media=(_photo(10),))
        passenger = _event(10, media=(_photo(10),))
        inbox = runner._ActiveAddressedInbox(PLACE, anchor, opening=(passenger,))
        inbox.revise(10, deleted=True)
        self.assertIsNone(inbox.take())
        with self.assertRaisesRegex(RuntimeError, "addressed input changed"):
            inbox.presented()
        self.assertEqual(inbox.read_ids(), [])

    def test_original_media_of_a_waiting_address_stays_separate(self):
        self.put(_event(10, media=(_photo(10),)))
        pending = {PLACE: deque([_photo(10), _photo(11)])}
        with patch.object(runner, "_room_policy_for_state", return_value={}), \
                patch.object(runner, "_group_context_frozen", return_value=("tape", ())), \
                patch.object(runner, "_group_native_projection", return_value=([], "", {})), \
                patch.object(runner, "_pending_media", pending):
            wake = runner._group_trigger_snapshot(
                PLACE, mid=11, message_ts=1011, kind="mention", addressed=True,
                query="owner", name="Owner", sender_id=7, is_owner=True,
                known=True, family=False)
        self.put(wake)
        self.assertEqual([ref.message_id for ref in self.slot[PLACE].media_snapshot], [11])

    def test_ready_epoch_batch_keeps_old_repair_ids_when_carrier_becomes_covered(self):
        self.put(_event(10, repair=("q10",)))
        self.put(_event(11, repair=("q11",)))
        self.assertTrue(receipts.record(PLACE, 500, delivery_key="run:older:0",
                                        observed_message_ids=[11]))
        self.put(_event(12, repair=("q12",)))
        self.assertEqual(set(self.slot[PLACE].epoch_repair_ids), {"q10", "q11", "q12"})


class Inbox(unittest.TestCase):
    """The turn mailbox: addresses that waited before the pass travel with its first request."""

    def test_opening_addresses_reach_the_first_request_once_and_are_never_repeated(self):
        chat = "-901__topic__2"
        opening = (_event(10, speaker="Алиса", chat=chat), _event(11, speaker="Боб", chat=chat))
        inbox = runner._ActiveAddressedInbox(chat, _event(12, speaker="Вера", chat=chat),
                                            opening=opening)
        self.assertIsNone(inbox.observed)
        first = inbox.take()
        self.assertIn("message_id=10; sender=Алиса]\nвопрос #10", first)
        self.assertIn("message_id=11; sender=Боб]\nвопрос #11", first)
        self.assertNotIn("message_id=12;", first, "якорь и так в кадре")
        self.assertIsNone(inbox.take(), "во втором запросе ничего не едет")
        inbox.put(opening[0])
        self.assertIsNone(inbox.take(), "то же сообщение вторично не подаётся")
        inbox.presented()
        self.assertEqual(inbox.read_ids(), [10, 11, 12])
        self.assertEqual(inbox.observed, 12)

    def test_a_live_arrival_after_the_opening_keeps_its_own_request(self):
        chat = "-901__topic__2"
        inbox = runner._ActiveAddressedInbox(chat, _event(12, speaker="Вера", chat=chat),
                                            opening=(_event(10, speaker="Алиса", chat=chat),))
        self.assertIn("message_id=10;", inbox.take())
        inbox.put(_event(13, speaker="Глеб", chat=chat))
        later = inbox.take()
        self.assertIn("message_id=13;", later)
        self.assertNotIn("message_id=10;", later, "живое прибытие — по-прежнему одно на запрос")

    def test_without_opening_the_mailbox_behaves_as_before(self):
        chat = "-901__topic__2"
        inbox = runner._ActiveAddressedInbox(chat, _event(12, speaker="Вера", chat=chat))
        self.assertIsNone(inbox.take())
        self.assertEqual(inbox.read_ids(), [])

    def test_the_end_of_a_turn_clears_the_marks_of_what_the_turn_showed(self):
        chat = "-901__topic__2"
        riding = tuple(replace(_event(mid, chat=chat), unread_during_turn=True) for mid in (10, 11))
        anchor = replace(_event(12, chat=chat), unread_during_turn=True, also_addressed=riding)
        inbox = runner._ActiveAddressedInbox(chat, anchor, opening=riding)
        self.assertIs(runner._mark_shown(anchor, inbox), anchor, "пока ничего не показано — как было")
        inbox.take()
        inbox.presented()
        shown = runner._mark_shown(anchor, inbox)
        self.assertFalse(shown.unread_during_turn)
        self.assertEqual([event.unread_during_turn for event in shown.also_addressed], [False, False],
                         "метка слетает и с ехавших внутри — иначе ответённое ждало бы второго прохода")


class Pass(_Registries, unittest.IsolatedAsyncioTestCase):
    """The pass of a place that holds several addresses."""

    def put(self, wake, chat=PASS_CHAT):
        return runner._install_group_wake(chat, wake)

    async def run_pass(self, *, silent=False, fail=False, during=None, while_waiting=None,
                       reply="ответ", follow_late=False):
        """One real `_run_pass`; the fake voice plays the boundary of the model's request.

        With `while_waiting` the one mind is held first: the hook runs while the pass is
        waiting for it, exactly the window in which more addresses can arrive."""
        client = _Client()
        if fail:
            client.send_message = AsyncMock(side_effect=RuntimeError("offline"))
        arm, seen, requests = Mock(), {}, []

        def voice(*args, **kwargs):
            inbox = agent._TURN_ADDRESSED_INBOUND.get()
            items = []
            if inbox is not None:
                items = [inbox.take(), inbox.take()]
                inbox.presented()
            requests.append([item for item in items if item is not None])
            seen.update(ctx=kwargs["ctx"], args=args)
            if during is not None:
                outcome = during()
                if outcome is not None:
                    return outcome
            if follow_late and inbox is not None and inbox.has_pending():
                items = [inbox.take(), inbox.take()]
                inbox.presented()
                requests.append([item for item in items if item is not None])
            return media.TurnEnvelope(text="" if silent else reply)

        lock, entered = None, asyncio.Event()
        if while_waiting is not None:
            lock = runner._OneMind()
            await lock.acquire()
            real_acquire = lock.acquire

            async def acquire_after_notice():
                entered.set()
                return await real_acquire()

            lock.acquire = acquire_after_notice
        with contextlib.ExitStack() as stack:
            for name, value in dict(
                    client=client,
                    _meta={PASS_CHAT: dict(entity=PASS_CHAT, is_dm=False, title="room", size=3,
                                           room_mode="normal", addressed=False)},
                    _last_pass=defaultdict(float), _passing=set(),
                    _pending_media=defaultdict(lambda: deque(maxlen=16)),
                    _recent_msgs=defaultdict(lambda: deque(maxlen=12)), _missed={}).items():
                stack.enter_context(patch.object(runner, name, value))
            if lock is not None:
                stack.enter_context(patch.object(runner, "_ONE_MIND", lock))
            stack.enter_context(patch.object(runner, "_cooldown", return_value=0.0))
            stack.enter_context(patch.object(runner, "_maybe_compact", side_effect=_no_compact))
            stack.enter_context(patch.object(runner, "_arm", arm))
            stack.enter_context(patch.object(agent, "voice_turn_envelope", side_effect=voice))
            if lock is None:
                await runner._run_pass(PASS_CHAT)
            else:
                task = asyncio.create_task(runner._run_pass(PASS_CHAT))
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                await while_waiting()
                lock.release()
                await asyncio.wait_for(task, timeout=5.0)
            await asyncio.sleep(0)
        seen["requests"] = requests
        return seen, arm, client

    def shown(self, seen):
        return "\n\n".join(seen["requests"][0]) if seen["requests"] else ""

    async def test_the_first_model_request_carries_every_waiting_address_once(self):
        for mid in (10, 11, 12):
            self.assertTrue(self.put(_event(mid, speaker=f"Алиса{mid}", text=f"вопрос #{mid}",
                                            chat=PASS_CHAT)))
        seen, _arm, client = await self.run_pass()
        self.assertEqual(len(seen["requests"]), 1, "обошлись одним запросом модели")
        self.assertEqual(len(seen["requests"][0]), 1, "все ожидавшие обращения — в первом запросе")
        for mid in (10, 11):
            self.assertEqual(self.shown(seen).count(f"message_id={mid}; sender=Алиса{mid}]"), 1,
                             f"обращение #{mid} видно ровно один раз")
            self.assertIn(f"sender=Алиса{mid}]\nвопрос #{mid}", self.shown(seen))
        self.assertNotIn("message_id=12;", self.shown(seen),
                         "якорь и так в кадре, второй раз его не шлют")
        self.assertEqual(len(client.sent), 1, "один ответ, не по одному на обращение")

    async def test_reply_receipt_covers_the_addresses_that_were_shown(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))
        _seen, _arm, client = await self.run_pass()
        self.assertEqual(client.sent, [(PASS_CHAT, "ответ", {"reply_to": 11})])
        receipts._CACHE.clear()
        for mid in (10, 11):
            self.assertTrue(receipts.covered(PASS_CHAT, mid),
                            "доставленный ответ покрывает и ехавшее с ним обращение")
            self.assertFalse(self.put(_event(mid, chat=PASS_CHAT)),
                             "после доставленного ответа их повторно не будят")
        self.assertNotIn(PASS_CHAT, self.slot)

    async def test_silence_is_a_decision_about_all_of_them_and_leaves_no_receipt(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))
        seen, _arm, client = await self.run_pass(silent=True)
        self.assertEqual(client.sent, [])
        self.assertIn("message_id=10;", self.shown(seen), "первое было показано до молчания")
        self.assertEqual(seen["ctx"].address_message_id, 11, "и второе — якорь этого хода")
        self.assertEqual(receipts.watermark(PASS_CHAT), 0, "молчание — не расписка доставки")
        self.assertNotIn(PASS_CHAT, self.slot, "и место свободно")

    async def test_the_pass_carries_the_authority_of_its_anchor_only(self):
        self.put(_event(10, chat=PASS_CHAT, speaker="Коля"))
        self.put(_event(11, chat=PASS_CHAT, speaker="Вера"))
        seen, _arm, _client = await self.run_pass()
        self.assertFalse(seen["ctx"].owner)
        self.assertEqual((seen["ctx"].address_message_id, seen["ctx"].principal_id), (11, 111))
        self.slot.clear()
        self.put(_event(20, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.put(_event(21, owner=True, speaker="Егор", chat=PASS_CHAT))
        seen, _arm, _client = await self.run_pass()
        self.assertTrue(seen["ctx"].owner, "два обращения владельца — один его проход")
        self.assertEqual((seen["ctx"].address_message_id, seen["ctx"].principal_id), (21, 7))

    async def test_an_address_that_came_while_the_pass_waited_is_not_left_behind(self):
        self.put(_event(10, chat=PASS_CHAT))

        async def while_waiting():
            # The one mind is busy (her own window, another chat): no live turn of this
            # place exists yet, so the new address joins the pending wake.
            self.assertTrue(self.put(_event(11, speaker="Вера", chat=PASS_CHAT)))

        stale, arm, client = await self.run_pass(while_waiting=while_waiting)
        self.assertEqual(stale["requests"], [], "устаревший проход не зовёт модель")
        self.assertEqual(client.sent, [], "и ничего не отправляет")
        arm.assert_called_once_with(PASS_CHAT)  # the scheduler fires the successor
        seen, _arm, client = await self.run_pass()
        self.assertEqual(seen["ctx"].address_message_id, 11, "проход пошёл по последнему")
        self.assertIn("message_id=10;", self.shown(seen), "а первое доехало с ним")
        self.assertEqual(len(client.sent), 1)
        self.assertNotIn(PASS_CHAT, self.slot)

    async def test_an_address_that_waited_outranks_an_ambient_pass(self):
        self.put(_event(20, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.put(_event(21, speaker="Коля", chat=PASS_CHAT))
        self.assertEqual(self.waiting[PASS_CHAT].message_id, 21)
        # The owner's address left the place without a pass, and an ordinary message
        # of the same room took the free slot before the timer fired.
        self.slot.clear()
        self.assertTrue(self.put(replace(_event(30, chat=PASS_CHAT), addressed=False, kind="ambient")))
        seen, _arm, client = await self.run_pass()
        self.assertEqual(seen["ctx"].address_message_id, 21, "адрес идёт раньше фона")
        self.assertNotIn(PASS_CHAT, self.waiting)
        self.assertEqual(client.sent, [(PASS_CHAT, "ответ", {"reply_to": 21})])

    async def test_the_waiting_address_gets_the_place_after_the_owners_pass(self):
        owner = _event(20, owner=True, speaker="Егор", chat=PASS_CHAT)
        self.put(owner)
        self.put(_event(21, speaker="Коля", text="вопрос Коли", chat=PASS_CHAT))
        self.put(_event(22, speaker="Вера", text="вопрос Веры", chat=PASS_CHAT))
        self.assertEqual(self.waiting[PASS_CHAT].message_id, 22)
        seen, arm, client = await self.run_pass()
        self.assertTrue(seen["ctx"].owner)
        self.assertEqual(seen["requests"][0], [], "чужие обращения не едут в проход владельца")
        self.assertEqual(client.sent, [(PASS_CHAT, "ответ", {"reply_to": 20})])
        self.assertNotIn(PASS_CHAT, self.waiting, "ждущие заняли освободившееся место")
        self.assertEqual((self.slot[PASS_CHAT].message_id, _ids(self.slot[PASS_CHAT].also_addressed)),
                         (22, [21]))
        arm.assert_called_once_with(PASS_CHAT)
        seen, _arm, client = await self.run_pass()
        self.assertFalse(seen["ctx"].owner, "их проход — без власти владельца")
        self.assertEqual(seen["ctx"].address_message_id, 22)
        self.assertIn("message_id=21;", self.shown(seen))
        self.assertNotIn("message_id=20;", self.shown(seen), "к владельцу они не прилипают")
        self.assertEqual(client.sent, [(PASS_CHAT, "ответ", {"reply_to": 22})])

    async def test_a_failed_pass_leaves_the_waiting_address_where_it_is(self):
        self.put(_event(20, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.put(_event(21, speaker="Коля", chat=PASS_CHAT))
        await self.run_pass(fail=True)
        self.assertEqual(self.slot[PASS_CHAT].message_id, 20, "свой проход остаётся")
        self.assertEqual(self.waiting[PASS_CHAT].message_id, 21, "чужой так и ждёт")

    async def test_a_stale_timer_with_a_waiting_address_serves_it(self):
        self.put(_event(20, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.put(_event(21, speaker="Коля", chat=PASS_CHAT))
        self.slot.clear()  # the owner's address left the place before its pass
        seen, _arm, client = await self.run_pass()
        self.assertEqual(seen["ctx"].address_message_id, 21)
        self.assertNotIn(PASS_CHAT, self.waiting)
        self.assertEqual(len(client.sent), 1)

    async def test_a_live_turn_takes_a_new_address_into_its_fifo_and_notes_no_loss(self):
        self.put(_event(20, chat=PASS_CHAT))

        def during():
            self.assertTrue(self.put(_event(22, speaker="Вера", text="пришло во время хода",
                                            chat=PASS_CHAT)))

        _seen, arm, _client = await self.run_pass(during=during)
        self.assertEqual(self.slot[PASS_CHAT].message_id, 22, "как и раньше: ждёт своего прохода")
        arm.assert_called_once_with(PASS_CHAT)
        rows = perception.recent_skips(50)
        self.assertFalse([r for r in rows if (r.get("meta") or {}).get("dropped")],
                         "живой ход не теряет обращение — и записи о потере нет")
        self.assertFalse([r for r in rows if (r.get("meta") or {}).get("carried")],
                         "и склейки здесь нет: адрес идёт через FIFO")

    async def test_a_room_closed_for_her_owes_no_pass_to_the_waiting_address(self):
        self.put(_event(20, owner=True, speaker="Егор", chat=PASS_CHAT,
                        media=(_photo(20, PASS_CHAT),)))
        self.put(_event(21, speaker="Коля", chat=PASS_CHAT, media=(_photo(21, PASS_CHAT),)))
        consume = Mock()
        with patch.object(runner, "_meta", {PASS_CHAT: dict(is_dm=False, peer_id=PASS_CHAT,
                                                           room_mode="normal")}), \
                patch.object(runner, "_resolve_room_mode", return_value=("frozen", False)), \
                patch.object(runner, "_note_room_mode_skip"), \
                patch.object(runner, "_consume_pending_media", consume), \
                patch.object(agent, "voice_turn_envelope",
                             side_effect=AssertionError("frozen room reached voice")):
            await runner._run_pass(PASS_CHAT)
        self.assertNotIn(PASS_CHAT, self.waiting)
        self.assertNotIn(PASS_CHAT, self.slot)
        self.assertEqual({call.args[1][0].message_id for call in consume.call_args_list},
                         {20, 21}, "медиа обоих сняты с очереди")

    async def test_the_answered_anchor_leaves_and_the_unanswered_passenger_stays(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))
        self.assertTrue(receipts.record(PASS_CHAT, 500, delivery_key="run:r:1",
                                        observed_message_ids=[11]))
        seen, _arm, _client = await self.run_pass()
        self.assertEqual(seen["ctx"].address_message_id, 10, "неотвеченное дождалось своего")
        self.assertNotIn("message_id=11;", self.shown(seen))
        self.assertNotIn(PASS_CHAT, self.slot)

    async def test_an_address_left_by_a_live_turn_and_the_waiting_one_share_one_pass(self):
        self.put(_event(20, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.put(_event(21, speaker="Коля", chat=PASS_CHAT))
        # Проход владельца отработал; пока он шёл, пришло ещё одно обращение — его ход
        # не прочитал и оставил в месте с меткой.
        self.slot.clear()
        self.slot[PASS_CHAT] = replace(_event(22, speaker="Вера", chat=PASS_CHAT),
                                       unread_during_turn=True)
        seen, _arm, client = await self.run_pass()
        self.assertEqual(seen["ctx"].address_message_id, 22)
        self.assertIn("message_id=21;", self.shown(seen), "ждавшее поехало с ним")
        self.assertNotIn("message_id=20;", self.shown(seen), "обращение владельца ни при чём")
        self.assertNotIn(PASS_CHAT, self.waiting)
        self.assertEqual(len(client.sent), 1)
        self.assertNotIn(PASS_CHAT, self.slot)

    async def test_an_anchor_deleted_during_the_pass_gives_shown_passengers_no_second_pass(self):
        for mid in (10, 11):
            self.assertTrue(self.put(replace(_event(mid, chat=PASS_CHAT), unread_during_turn=True)))
        self.assertTrue(self.put(_event(12, chat=PASS_CHAT)))

        def during():
            # Самое позднее обращение сняли, пока ход идёт: ранние остаются в месте.
            self.assertTrue(runner._hand_over_deleted_anchor(PASS_CHAT, 12))

        seen, arm, client = await self.run_pass(during=during)
        for mid in (10, 11):
            self.assertEqual(self.shown(seen).count(f"message_id={mid};"), 1)
        self.assertEqual(len(client.sent), 1)
        self.assertNotIn(PASS_CHAT, self.slot, "показанные и покрытые распиской не будят вторично")
        arm.assert_not_called()

    async def test_retry_keeps_bundle_when_new_address_arrives(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))

        def during():
            self.put(_event(12, chat=PASS_CHAT))
            raise RuntimeError("synthetic provider failure")

        await self.run_pass(during=during)
        wake = self.slot[PASS_CHAT]
        self.assertEqual(sorted(_ids(runner._events_of(wake))), [10, 11, 12])

    async def test_failed_envelope_keeps_bundle_and_new_arrivals_for_retry(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))

        def during():
            self.put(_event(12, chat=PASS_CHAT))
            self.put(_event(13, chat=PASS_CHAT))
            return media.TurnEnvelope(failed=True)

        await self.run_pass(during=during)
        wake = self.slot[PASS_CHAT]
        self.assertEqual(sorted(_ids(runner._events_of(wake))), [10, 11, 12, 13])

    async def test_explicit_reply_targets_a_passenger_outside_the_recent_ring(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))
        _, _, client = await self.run_pass(reply="ОТВЕТ->#10 ответ")
        self.assertEqual(client.sent, [(PASS_CHAT, "ответ", {"reply_to": 10})])

    async def test_distinct_mixed_authority_arrivals_never_enter_the_live_pass(self):
        for first_owner, late_owner in ((False, True), (True, False)):
            with self.subTest(first_owner=first_owner, late_owner=late_owner):
                self.slot.clear()
                self.waiting.clear()
                runner._active_addressed_inboxes.clear()
                first = _event(20, owner=first_owner, chat=PASS_CHAT)
                late = _event(21, owner=late_owner, chat=PASS_CHAT)
                self.put(first)
                inbox = runner._ActiveAddressedInbox(PASS_CHAT, first)
                runner._active_addressed_inboxes[PASS_CHAT] = inbox
                self.assertTrue(self.put(late))
                self.assertIsNone(inbox.take(), 'другая власть не попадает в живой FIFO')
                self.assertEqual(self.slot[PASS_CHAT].message_id, 20 if first_owner else 21)
                self.assertEqual(self.waiting[PASS_CHAT].message_id, 21 if first_owner else 20)

    async def test_registry_authority_never_admits_a_follow_on_into_the_opposite_live_pass(self):
        first = _event(20, owner=False, chat=PASS_CHAT)
        self.put(first)
        inbox = runner._ActiveAddressedInbox(PASS_CHAT, first)
        runner._active_addressed_inboxes[PASS_CHAT] = inbox
        self.put(_event(21, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.put(_event(22, owner=True, speaker="Егор", chat=PASS_CHAT))
        self.assertIsNone(inbox.take(), "C идёт за B в owner-pass, не в чужой активный FIFO")
        self.assertEqual(self.slot[PASS_CHAT].message_id, 22)
        self.assertEqual(_ids(self.slot[PASS_CHAT].also_addressed), [21])
        self.assertEqual(self.waiting[PASS_CHAT].message_id, 20)

    async def test_an_address_never_enters_an_ambient_live_pass(self):
        ambient = replace(_event(20, chat=PASS_CHAT), addressed=False, kind="ambient", owner=False)
        self.put(ambient)
        inbox = runner._ActiveAddressedInbox(PASS_CHAT, ambient)
        runner._active_addressed_inboxes[PASS_CHAT] = inbox
        self.assertTrue(self.put(_event(21, owner=True, speaker="Егор", chat=PASS_CHAT)))
        self.assertIsNone(inbox.take(), "ambient pass не получает адресную власть")
        self.assertEqual(self.slot[PASS_CHAT].message_id, 21)

    async def test_an_empty_registry_still_cannot_open_the_active_pass_to_another_authority(self):
        owner = _event(20, owner=True, speaker="Егор", chat=PASS_CHAT)
        self.put(owner)
        inbox = runner._ActiveAddressedInbox(PASS_CHAT, owner)
        runner._active_addressed_inboxes[PASS_CHAT] = inbox
        self.slot.clear()  # deletion withdrew the registry anchor, not the active pass
        self.put(_event(21, owner=False, chat=PASS_CHAT))
        self.assertIsNone(inbox.take())
        self.assertEqual(self.slot[PASS_CHAT].message_id, 21)

    async def test_explicit_reply_can_target_an_address_admitted_during_the_pass(self):
        self.put(_event(10, chat=PASS_CHAT))

        def during():
            self.put(_event(12, speaker='Вера', text='поздний вопрос', chat=PASS_CHAT))

        seen, _, client = await self.run_pass(during=during, reply='ОТВЕТ->#12 ответ',
                                              follow_late=True)
        self.assertIn('message_id=12;', seen['requests'][1][0])
        self.assertEqual(client.sent, [(PASS_CHAT, 'ответ', {'reply_to': 12})])

    async def test_terminal_silence_settles_a_text_only_address_admitted_during_the_pass(self):
        self.put(_event(10, chat=PASS_CHAT))

        def during():
            self.put(_event(12, speaker='Вера', text='поздний вопрос', chat=PASS_CHAT))

        seen, arm, client = await self.run_pass(during=during, silent=True, follow_late=True)
        self.assertIn('message_id=12;', seen['requests'][1][0])
        self.assertEqual(client.sent, [])
        self.assertNotIn(PASS_CHAT, self.slot)
        arm.assert_not_called()

    async def test_an_edit_after_presented_is_requeued_and_survives_terminal_cleanup(self):
        original = _event(10, chat=PASS_CHAT, text="старый текст")
        self.put(original)

        def during():
            inbox = agent._TURN_ADDRESSED_INBOUND.get()
            self.assertEqual(inbox.read_ids(), [10], "старый текст уже ушёл провайдеру")
            inbox.revise(10, query="исправленный текст", author="Алиса Нов")
            self.slot[PASS_CHAT] = replace(
                self.slot[PASS_CHAT], query="исправленный текст",
                inbound_text="исправленный текст", speaker="Алиса Нов")

        _seen, arm, _client = await self.run_pass(during=during, silent=True)
        self.assertEqual(self.slot[PASS_CHAT].inbound_text, "исправленный текст",
                         "терминальное молчание не съело исправление")
        arm.assert_called_once_with(PASS_CHAT)
        seen, _arm, _client = await self.run_pass(silent=True)
        self.assertEqual(seen["ctx"].address_message_id, 10)
        self.assertEqual(seen["ctx"].origin_text, "исправленный текст")
        self.assertNotIn(PASS_CHAT, self.slot)

    async def test_an_edit_after_presented_can_reach_the_same_live_turn_once(self):
        self.put(_event(10, chat=PASS_CHAT, text="старый текст"))

        def during():
            inbox = agent._TURN_ADDRESSED_INBOUND.get()
            inbox.revise(10, query="исправленный текст", author="Алиса Нов")
            self.slot[PASS_CHAT] = replace(
                self.slot[PASS_CHAT], query="исправленный текст",
                inbound_text="исправленный текст", speaker="Алиса Нов")

        seen, arm, _client = await self.run_pass(during=during, silent=True, follow_late=True)
        self.assertEqual(len(seen["requests"]), 2)
        self.assertIn("message_id=10; sender=Алиса Нов]\nисправленный текст",
                      seen["requests"][1][0])
        self.assertNotIn(PASS_CHAT, self.slot, "исправление уже показано — третьего прохода нет")
        arm.assert_not_called()

    async def test_a_receipt_for_the_old_text_cannot_consume_a_post_presented_edit(self):
        self.put(_event(10, chat=PASS_CHAT, text="старый текст"))
        real_record = receipts.record

        def record_then_edit(*args, **kwargs):
            written = real_record(*args, **kwargs)
            inbox = runner._active_addressed_inboxes[PASS_CHAT]
            inbox.revise(10, query="исправленный текст", author="Алиса Нов")
            wake = self.slot[PASS_CHAT]
            revised = runner._revise_wake_members(
                PASS_CHAT, wake, 10, query="исправленный текст", author="Алиса Нов")
            if revised is None:
                self.slot.pop(PASS_CHAT, None)
            else:
                self.slot[PASS_CHAT] = revised
            return written

        with patch.object(receipts, "record", side_effect=record_then_edit):
            _seen, arm, _client = await self.run_pass(reply="ответ на старый текст")
        self.assertIn(PASS_CHAT, self.slot,
                      "receipt старого текста не съедает исправление до terminal cleanup")
        self.assertEqual(self.slot[PASS_CHAT].inbound_text, "исправленный текст")
        arm.assert_called_once_with(PASS_CHAT)
        seen, _arm, _client = await self.run_pass(silent=True)
        self.assertEqual(seen["ctx"].origin_text, "исправленный текст",
                         "и следующий проход не выбрасывает его по старому receipt")
        self.assertNotIn(PASS_CHAT, self.slot)

    async def test_an_edit_waiting_for_the_refresh_lock_survives_terminal_cleanup(self):
        self.put(_event(10, chat=PASS_CHAT))
        inbox = runner._ActiveAddressedInbox(PASS_CHAT, self.slot[PASS_CHAT])
        runner._active_addressed_inboxes[PASS_CHAT] = inbox
        inbox.presented()
        self.assertTrue(receipts.record(PASS_CHAT, 500, delivery_key="run:r:old",
                                        observed_message_ids=[10]))
        lock = asyncio.Lock()
        await lock.acquire()  # an unrelated edit owns the per-chat refresh lock
        with patch.object(runner, "_WAKE_REFRESH_LOCKS", {PASS_CHAT: lock}), \
                patch.object(runner, "_build_refreshed_group_wake",
                             side_effect=lambda _chat, wake, **_kwargs: wake):
            correction = asyncio.create_task(runner._refresh_group_wake_context_offloop(
                PASS_CHAT, message_id=10, query="исправленный текст", author="Алиса Нов"))
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(inbox.pending_ids(), {10})

            # The old reply is receipted and its active inbox reaches terminal cleanup
            # while the correction is still waiting for the refresh lock.
            runner._active_addressed_inboxes.pop(PASS_CHAT, None)
            runner._release_answered_wake(
                PASS_CHAT, _event(10, chat=PASS_CHAT),
                opening_ids=inbox.read_ids(), preserve_ids=inbox.pending_ids())
            lock.release()
            refreshed = await asyncio.wait_for(correction, timeout=2.0)

        self.assertTrue(refreshed, "ожидавшее lock исправление завершает новый pending wake")
        self.assertIn(PASS_CHAT, self.slot)
        revised = next(event for event in runner._events_of(self.slot[PASS_CHAT])
                       if event.message_id == 10)
        self.assertEqual((revised.inbound_text, revised.speaker),
                         ("исправленный текст", "Алиса Нов"))
        self.assertTrue(revised.unread_during_turn,
                        "старый receipt не имеет власти над новой редакцией")

    async def test_a_pass_waits_for_a_durable_snapshot_before_it_can_settle_notices(self):
        self.put(_event(10, chat=PASS_CHAT))
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            core_notices.note_incoming(
                kind="mention", chat_id=PASS_CHAT, chat_title="room", who="Алиса",
                message_id=10, gist="question", private=False, ts=time.time())
            with patch.object(runner.bufstore, "STATE_DIR", self.root / "memory/.state"), \
                    patch.object(runner, "_under_tests", return_value=False), \
                    patch.object(runner, "_write_group_wake_state", return_value=False), \
                    patch.object(runner, "_defer_pass", Mock()) as defer:
                seen, _arm, client = await self.run_pass()
            self.assertEqual(seen["requests"], [])
            self.assertEqual(client.sent, [], "без durable snapshot проход не исполняется")
            defer.assert_called_once()
            self.assertEqual([row["message_id"] for row in core_notices.pending()], ["10"],
                             "notice остаётся последним recoverable следом")

    async def test_restart_restores_and_arms_pending_addresses_with_authority_and_media(self):
        owner = replace(
            _event(30, owner=True, speaker="Егор", chat=PASS_CHAT,
                   media=(_photo(30, PASS_CHAT),), repair=("q-30",)),
            epoch_snapshot={"anchor": 30, "envelope": {"blocks": []}},
            occurrence_sidecar={"current": [{"message_id": 30}]},
        )
        owner = replace(owner, anchor_media_snapshot=owner.media_snapshot)
        other = _event(31, owner=False, speaker="Коля", chat=PASS_CHAT,
                       text="вопрос Коли", media=(_photo(31, PASS_CHAT),))
        self.put(owner)
        self.put(other)
        state_dir = self.root / "memory/.state"
        with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                patch.object(runner, "_meta", {}), \
                patch.object(runner, "_room_policy_for_state", return_value={}), \
                patch.object(runner, "_route_from_state",
                             return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                patch.object(runner, "_arm") as arm:
            self.assertTrue(runner._persist_group_wake_state(force=True))
            self.slot.clear()
            self.waiting.clear()
            chats = await runner._restore_group_wakes_after_restart()
            self.assertEqual(chats, (PASS_CHAT,))
            restored_owner = self.slot[PASS_CHAT]
            restored_other = self.waiting[PASS_CHAT]
            self.assertTrue(restored_owner.owner)
            self.assertEqual(restored_owner.inbound_text, "вопрос #30")
            self.assertEqual(restored_owner.epoch_snapshot["anchor"], 30)
            self.assertEqual(restored_owner.epoch_repair_ids, ("q-30",))
            self.assertEqual(restored_owner.occurrence_sidecar["current"][0]["message_id"], 30)
            self.assertEqual(restored_owner.media_snapshot[0].path,
                             Path(f"/sandbox/photo30.png"))
            self.assertFalse(restored_other.owner)
            self.assertEqual(restored_other.sender_id, 131)
            self.assertEqual(restored_other.media_snapshot[0].message_id, 31)
            arm.assert_called_once_with(PASS_CHAT)

    async def test_waiting_duplicate_cannot_enter_owner_mailbox(self):
        owner = _event(20, owner=True, chat=PASS_CHAT)
        other = _event(21, chat=PASS_CHAT)
        self.put(owner)
        self.put(other)
        inbox = runner._ActiveAddressedInbox(PASS_CHAT, owner)
        runner._active_addressed_inboxes[PASS_CHAT] = inbox
        self.put(other)
        self.assertIsNone(inbox.take())
        self.assertEqual(self.slot[PASS_CHAT].message_id, 20)

    async def test_receipt_for_passenger_after_queueing_removes_it(self):
        self.put(_event(10, chat=PASS_CHAT))
        self.put(_event(11, chat=PASS_CHAT))
        self.assertTrue(receipts.record(PASS_CHAT, 500, delivery_key="run:older:0",
                                        observed_message_ids=[10]))
        seen, _, _ = await self.run_pass()
        self.assertNotIn("message_id=10;", self.shown(seen))

    async def test_owner_pass_leaves_notice_for_separately_waiting_address(self):
        state = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", state):
            for mid in (20, 21):
                core_notices.note_incoming(kind="mention", chat_id=PASS_CHAT, chat_title="room",
                                           who=f"speaker {mid}", message_id=mid,
                                           gist=f"question {mid}", private=False, ts=time.time())
                self.put(_event(mid, owner=mid == 20, chat=PASS_CHAT))
            self.assertEqual(len(core_notices.pending()), 2)
            await self.run_pass()
            self.assertEqual(self.slot[PASS_CHAT].message_id, 21)
            self.assertEqual([row["message_id"] for row in core_notices.pending()], ["21"])


class Revisions(_Registries, unittest.TestCase):
    """Edits and deletions of messages whose addresses are still waiting."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(runner, "_room_policy_for_state", return_value={}))
        self.stack.enter_context(patch.object(runner, "_group_context_frozen",
                                              return_value=("свежая лента", ())))

    def pending(self):
        self.put(_event(10))
        self.put(_event(11))
        self.put(_event(12))
        return self.slot[PLACE]

    def test_an_edit_of_a_carried_address_updates_its_text_and_author(self):
        self.pending()
        self.assertTrue(runner._refresh_group_wake_context(
            PLACE, message_id=10, query="вопрос #10 (исправлен)", author="Алиса Нов"))
        carried = {event.message_id: event for event in self.slot[PLACE].also_addressed}
        self.assertEqual((carried[10].inbound_text, carried[10].speaker),
                         ("вопрос #10 (исправлен)", "Алиса Нов"))
        self.assertEqual(carried[11].inbound_text, "вопрос #11", "сосед не тронут")
        self.assertEqual(self.slot[PLACE].message_id, 12)
        self.assertEqual(self.slot[PLACE].context_snapshot, "свежая лента")

    def test_a_delete_of_a_carried_address_removes_only_that_one(self):
        self.pending()
        self.assertTrue(runner._refresh_group_wake_context(PLACE, message_id=11, deleted=True))
        self.assertEqual(_ids(self.slot[PLACE].also_addressed), [10])
        self.assertEqual(self.slot[PLACE].message_id, 12)

    def test_a_delete_of_the_anchor_hands_the_pass_to_the_newest_passenger(self):
        self.pending()
        self.assertTrue(runner._hand_over_deleted_anchor(PLACE, 12))
        self.assertEqual((self.slot[PLACE].message_id, _ids(self.slot[PLACE].also_addressed)),
                         (11, [10]))

    def test_a_delete_of_the_last_address_leaves_the_place_free(self):
        self.pending()
        self.assertTrue(runner._hand_over_deleted_anchor(PLACE, 12))
        self.assertTrue(runner._hand_over_deleted_anchor(PLACE, 11))
        self.assertTrue(runner._hand_over_deleted_anchor(PLACE, 10))
        self.assertNotIn(PLACE, self.slot)

    def test_a_delete_of_another_message_is_not_the_anchor(self):
        self.pending()
        self.assertFalse(runner._hand_over_deleted_anchor(PLACE, 99))
        self.assertEqual(self.slot[PLACE].message_id, 12)

    def test_a_delete_of_the_waiting_anchor_keeps_the_rest_waiting(self):
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Коля"))
        self.put(_event(32, speaker="Вера"))
        self.assertEqual(self.waiting[PLACE].message_id, 32)
        self.assertTrue(runner._refresh_group_wake_context(PLACE, message_id=32, deleted=True))
        self.assertEqual((self.waiting[PLACE].message_id, self.waiting[PLACE].also_addressed),
                         (31, ()))
        self.assertEqual(self.slot[PLACE].message_id, 30, "обращение владельца не тронуто")

    def test_a_delete_of_the_last_waiting_address_ends_the_waiting(self):
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Коля"))
        self.assertTrue(runner._refresh_group_wake_context(PLACE, message_id=31, deleted=True))
        self.assertNotIn(PLACE, self.waiting)
        self.assertEqual(self.slot[PLACE].message_id, 30)

    def test_an_edit_of_the_waiting_anchor_updates_it(self):
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Коля"))
        self.assertTrue(runner._refresh_group_wake_context(
            PLACE, message_id=31, query="вопрос Коли (исправлен)", author="Коля Нов"))
        self.assertEqual((self.waiting[PLACE].inbound_text, self.waiting[PLACE].speaker),
                         ("вопрос Коли (исправлен)", "Коля Нов"))


class _Deleted:
    """What Telegram hands over for one removed message of the place."""

    def __init__(self, mid):
        self.chat_id, self.deleted_ids = -900, [mid]


class Deletion(_Registries, unittest.IsolatedAsyncioTestCase):
    """The real `on_deleted` when several addresses wait in one place.

    The archive and life writers around it are replaced: only what the handler does
    with the pending addresses is under test.
    """

    def setUp(self):
        super().setUp()
        for name, value in (
                ("_group_archive_enabled", Mock(return_value=True)),
                ("_resolve_room_mode", Mock(return_value=("normal", False))),
                ("_arm", Mock()),
                ("_replace_buffer_message", Mock()),
                ("_record_life_message_offloop", AsyncMock(return_value=True)),
                ("_revise_recent_message", Mock()),
                ("_drop_pending_message_media", Mock()),
                ("_sync_buffer_from_hot", Mock()),
                ("_pending_media", defaultdict(lambda: deque(maxlen=16))),
                ("_room_policy_for_state", Mock(return_value={})),
                ("_group_context_frozen", Mock(return_value=("свежая лента", ()))),
                ("_deletion_projection_conversations", Mock(return_value=(PLACE,))),
        ):
            self.stack.enter_context(patch.object(runner, name, value))
        for module, name, value in (
                (runner.rooms, "is_allowed", Mock(return_value=True)),
                (runner.bufstore, "meta_update", Mock()),
                (runner.memory_life, "note_message_revision", Mock()),
                (runner.telegram_followups.LEDGER, "delete_response", Mock(return_value=None)),
                (runner.group_context, "latest_message", Mock(return_value={})),
                (runner.group_context, "append_deletion_retry", Mock(return_value=True)),
        ):
            self.stack.enter_context(patch.object(module, name, value))

    def noted(self):
        return sorted(int(row["detail"].split("#")[1].split(" ")[0])
                      for row in perception.recent_skips(50)
                      if row.get("stage") == "deleted_address")

    async def test_a_deleted_passenger_is_noted_and_the_rest_keeps_its_pass(self):
        for mid in (10, 11, 12):
            self.put(_event(mid))
        await runner.on_deleted(_Deleted(11))
        self.assertEqual((self.slot[PLACE].message_id, _ids(self.slot[PLACE].also_addressed)),
                         (12, [10]))
        self.assertEqual(self.noted(), [11], "и обращение названо — оно тоже ждало ответа")
        runner._arm.assert_called_once_with(PLACE)

    async def test_a_deleted_anchor_hands_the_pass_to_the_newest_passenger(self):
        self.put(_event(10))
        self.put(_event(11))
        await runner.on_deleted(_Deleted(11))
        self.assertEqual((self.slot[PLACE].message_id, self.slot[PLACE].also_addressed), (10, ()))
        self.assertEqual(self.noted(), [11])
        runner._arm.assert_called_once_with(PLACE)

    async def test_a_deleted_waiting_address_is_noted_and_the_owner_is_untouched(self):
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Коля"))
        self.put(_event(32, speaker="Вера"))
        await runner.on_deleted(_Deleted(31))
        self.assertEqual((self.waiting[PLACE].message_id, self.waiting[PLACE].also_addressed),
                         (32, ()))
        self.assertEqual((self.slot[PLACE].message_id, self.slot[PLACE].owner), (30, True),
                         "обращение владельца на месте")
        self.assertEqual(self.noted(), [31])

    async def test_a_deleted_address_behind_the_owner_leaves_the_rest_of_the_queue(self):
        """Владельца в месте уже нет: ждущие одни, и запись о снятом обращении тоже одна."""
        self.put(_event(30, owner=True, speaker="Егор"))
        self.put(_event(31, speaker="Коля"))
        self.slot.clear()
        await runner.on_deleted(_Deleted(31))
        self.assertNotIn(PLACE, self.waiting)
        self.assertEqual(self.noted(), [31])

    async def test_an_unrelated_deleted_message_notes_no_address(self):
        self.put(_event(10))
        self.put(_event(11))
        await runner.on_deleted(_Deleted(99))
        self.assertEqual(self.noted(), [])
        self.assertEqual((self.slot[PLACE].message_id, _ids(self.slot[PLACE].also_addressed)),
                         (11, [10]), "ожидание лишь обновило ленту")

    async def test_deleted_anchor_is_not_resurrected_from_the_restart_snapshot(self):
        self.put(_event(10))
        self.put(_event(11))
        with patch.object(runner.bufstore, "STATE_DIR", self.root / "memory/.state"), \
                patch.object(runner, "_under_tests", return_value=False):
            self.assertTrue(runner._persist_group_wake_state(force=True))
            await runner.on_deleted(_Deleted(11))
            self.slot.clear()
            self.assertEqual(runner._restore_group_wake_state(), (PLACE,))
            self.assertEqual(self.slot[PLACE].message_id, 10)
            self.assertNotEqual(self.slot[PLACE].message_id, 11)

    async def test_a_failed_deletion_snapshot_keeps_notice_and_cannot_resurrect_the_anchor(self):
        self.put(_event(10))
        self.put(_event(11))
        state_dir = self.root / "memory/.state"
        notices = state_dir / "notices.json"
        with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                patch.object(runner, "_under_tests", return_value=False), \
                patch.object(core_notices, "STATE_FILE", notices):
            core_notices.note_incoming(
                kind="mention", chat_id=PLACE, chat_title="room", who="Алиса",
                message_id=11, gist="question", private=False, ts=time.time())
            self.assertTrue(runner._persist_group_wake_state(force=True))
            with patch.object(runner, "_write_group_wake_state", return_value=False), \
                    patch.object(runner, "_buffer_revision_source",
                                 side_effect=lambda _chat, mid: f"{mid}:delete" if mid == 11 else ""):
                await runner.on_deleted(_Deleted(11))
                self.assertEqual([row["message_id"] for row in core_notices.pending()], ["11"],
                                 "неудачная запись не позволяет снять notice")
                self.slot.clear()
                self.waiting.clear()
                self.assertEqual(runner._restore_group_wake_state(), (PLACE,))
                self.assertEqual(self.slot[PLACE].message_id, 10,
                                 "устаревший snapshot не воскрешает удалённый #11")
                self.assertNotIn(11, _ids(runner._events_of(self.slot[PLACE])))

    async def test_restore_uses_durable_deletion_after_its_buffer_marker_was_evicted(self):
        self.put(_event(10))
        self.put(_event(11))
        state_dir = self.root / "memory/.state"
        with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                patch.object(runner, "_under_tests", return_value=False):
            self.assertTrue(runner._persist_group_wake_state(force=True))
            with patch.object(runner, "_write_group_wake_state", return_value=False):
                await runner.on_deleted(_Deleted(11))
            # Later traffic evicted the bounded 11:delete marker.  The canonical
            # group archive still holds the terminal tombstone.
            self.slot.clear()
            self.waiting.clear()
            with patch.object(runner, "_buffer_revision_source", return_value=""), \
                    patch.object(runner.group_context, "latest_message",
                                 side_effect=lambda _peer, mid: (
                                     {"kind": "deletion"} if mid == 11 else None)) as archived:
                self.assertEqual(runner._restore_group_wake_state(), (PLACE,))
            self.assertEqual(self.slot[PLACE].message_id, 10)
            self.assertNotIn(11, _ids(runner._events_of(self.slot[PLACE])))
            self.assertIn(11, [call.args[1] for call in archived.call_args_list])

    async def test_unrelated_deletion_preserves_media_evicted_from_pending_queue(self):
        self.put(_event(10, media=(_photo(10),)))
        self.put(_event(11, media=(_photo(11),)))
        runner._pending_media[PLACE].append(_photo(11))
        await runner.on_deleted(_Deleted(99))
        self.assertEqual({ref.message_id for ref in self.slot[PLACE].media_snapshot}, {10, 11})

    async def test_deleted_waiting_passenger_does_not_ride_as_aggregated_media(self):
        self.put(_event(20, owner=True))
        self.put(_event(10, media=(_photo(10),)))
        self.put(_event(11, media=(_photo(11),)))
        state = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", state):
            for mid in (10, 11, 20):
                core_notices.note_incoming(kind="mention", chat_id=PLACE, chat_title="room",
                                           who="speaker", message_id=mid, gist="question", private=False)
            await runner.on_deleted(_Deleted(10))
            self.assertEqual({row["message_id"] for row in core_notices.pending()}, {"11", "20"})
        waiting = self.waiting[PLACE]
        self.assertEqual(_ids(runner._events_of(waiting)), [11])
        self.assertEqual([ref.message_id for ref in waiting.media_snapshot], [11])


class DurableRecovery(_Registries, unittest.IsolatedAsyncioTestCase):
    """Crash recovery must preserve freshness, not merely write some JSON."""

    async def test_notice_recovery_restores_address_after_snapshot_loss(self):
        wake = replace(
            _event(10, owner=True, speaker="Егор", chat=PASS_CHAT,
                   media=(_photo(10, PASS_CHAT),)),
            epoch_snapshot={"anchor": 10, "envelope": {"blocks": []}},
        )
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            core_notices.note_incoming(
                kind="mention", chat_id=PASS_CHAT, chat_title="room", who="Егор",
                message_id=10, gist="question", private=False, ts=time.time())
            self.assertTrue(core_notices.attach_group_wake_recovery(
                PASS_CHAT, 10, runner._wake_state(wake)))
            with patch.object(runner.bufstore, "STATE_DIR", self.root / "memory/.state"), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm") as arm:
                chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (PASS_CHAT,))
        restored = self.slot[PASS_CHAT]
        self.assertTrue(restored.owner)
        self.assertEqual(restored.epoch_snapshot["anchor"], 10)
        self.assertEqual([ref.message_id for ref in restored.media_snapshot], [10])
        arm.assert_called_once_with(PASS_CHAT)

    async def test_notice_capacity_cannot_evict_pending_recovery(self):
        """Every carried address must survive even past the display-notice CAP."""
        events = [_event(mid, chat=PASS_CHAT) for mid in range(1, core_notices.CAP + 2)]
        self.slot[PASS_CHAT] = replace(events[-1], also_addressed=tuple(events[:-1]))
        self.assertEqual(len(runner._events_of(self.slot[PASS_CHAT])), core_notices.CAP + 1)
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            self.assertTrue(await runner._ensure_pending_group_wake_recovery(PASS_CHAT))
            rows = core_notices.pending()
        recovery = {int(row["message_id"]): row["group_wake"] for row in rows
                    if isinstance(row.get("group_wake"), dict)}
        self.assertEqual(set(recovery), set(range(1, core_notices.CAP + 2)))
        self.assertEqual(recovery[1]["inbound_text"], "вопрос #1")
        self.assertEqual(recovery[core_notices.CAP + 1]["inbound_text"],
                         f"вопрос #{core_notices.CAP + 1}")

    async def test_ordinary_notice_overflow_cannot_evict_recovery(self):
        """A busy neighbouring room cannot delete another room's crash fallback."""
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            self.assertTrue(core_notices.attach_group_wake_recovery(
                PASS_CHAT, 1, runner._wake_state(_event(1, chat=PASS_CHAT))))
            for mid in range(2, core_notices.CAP + 3):
                core_notices.note_incoming(
                    kind="mention", chat_id=NEIGHBOUR, chat_title="busy", who="Боб",
                    message_id=mid, gist="шум", private=False)
            rows = core_notices.pending()
        recovery = {row["message_id"]: row["group_wake"] for row in rows
                    if isinstance(row.get("group_wake"), dict)}
        self.assertEqual(list(recovery), ["1"])
        self.assertEqual(recovery["1"]["inbound_text"], "вопрос #1")

    async def test_a_newer_primary_snapshot_wins_over_its_stale_notice_fallback(self):
        unique_passenger = _event(
            9, text="уникальный fallback-passenger", speaker="Боб", chat=PASS_CHAT)
        stale = replace(
            _event(10, text="старый текст", speaker="Алиса", chat=PASS_CHAT,
                   media=(_photo(10, PASS_CHAT),), repair=("old-repair",)),
            epoch_snapshot={"anchor": "old", "envelope": {"blocks": []}},
            also_addressed=(unique_passenger,),
        )
        fresh = replace(
            stale, query="исправленный текст", inbound_text="исправленный текст",
            speaker="Алиса Нов", context_snapshot="исправленная лента",
            epoch_snapshot={"anchor": "fresh", "envelope": {"blocks": []}},
            epoch_repair_ids=("fresh-repair",), also_addressed=(),
        )
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            core_notices.note_incoming(
                kind="mention", chat_id=PASS_CHAT, chat_title="room", who="Алиса",
                message_id=10, gist="старый текст", private=False, ts=time.time())
            self.assertTrue(core_notices.attach_group_wake_recovery(
                PASS_CHAT, 10, runner._wake_state(stale)))
            self.put(fresh, PASS_CHAT)
            with patch.object(runner.bufstore, "STATE_DIR", self.root / "memory/.state"):
                self.assertTrue(runner._persist_group_wake_state(force=True))
            self.slot.clear()
            self.waiting.clear()
            with patch.object(runner.bufstore, "STATE_DIR", self.root / "memory/.state"), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm"):
                chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (PASS_CHAT,))
        restored = self.slot[PASS_CHAT]
        self.assertEqual(restored.inbound_text, "исправленный текст")
        self.assertEqual(restored.speaker, "Алиса Нов")
        self.assertEqual(restored.context_snapshot, "исправленная лента")
        self.assertEqual(restored.epoch_snapshot["anchor"], "fresh")
        self.assertEqual(restored.epoch_repair_ids, ("fresh-repair",))
        self.assertEqual(_ids(restored.also_addressed), [9])
        self.assertEqual(restored.also_addressed[0].inbound_text,
                         "уникальный fallback-passenger")

    async def test_terminal_room_close_does_not_resurrect_consumed_fallbacks(self):
        owner = _event(20, owner=True, speaker="Егор", chat=PASS_CHAT)
        waiting = _event(21, speaker="Коля", chat=PASS_CHAT)
        foreign = _event(30, speaker="Вера", chat=NEIGHBOUR)
        self.put(owner, PASS_CHAT)
        self.put(waiting, PASS_CHAT)
        state_dir = self.root / "memory/.state"
        notices = state_dir / "notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            for event in (owner, waiting, foreign):
                chat = PASS_CHAT if event.message_id != 30 else NEIGHBOUR
                self.assertTrue(core_notices.attach_group_wake_recovery(
                    chat, event.message_id, runner._wake_state(event)))
            # An ordinary notice in the closed room is not recovery evidence for an
            # address consumed here, and must not be caught by a broad room cleanup.
            core_notices.note_incoming(
                kind="mention", chat_id=PASS_CHAT, chat_title="room", who="Боб",
                message_id=99, gist="unrelated", private=False, ts=time.time())
            with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                    patch.object(runner, "_under_tests", return_value=False), \
                    patch.object(runner, "_resolve_room_mode", return_value=("frozen", False)), \
                    patch.object(runner, "_note_room_mode_skip"), \
                    patch.object(runner, "_consume_pending_media"):
                self.assertEqual(runner._gate_group_wake_room_mode(
                    PASS_CHAT, PASS_CHAT, owner, where="regression"), ("frozen", "closed"))
            self.assertNotIn(PASS_CHAT, self.slot)
            self.assertNotIn(PASS_CHAT, self.waiting)
            rows = core_notices.pending()
            self.assertEqual(
                {(row["chat_id"], row["message_id"]) for row in rows
                 if isinstance(row.get("group_wake"), dict)},
                {(NEIGHBOUR, "30")},
                "terminal close removes exactly its current/waiting fallback IDs")
            self.assertIn((PASS_CHAT, "99"),
                          {(row["chat_id"], row["message_id"]) for row in rows})

            self.slot.clear()
            self.waiting.clear()
            with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 side_effect=lambda chat: runner.telegram_topics.TopicRoute(chat, None)), \
                    patch.object(runner, "_arm"):
                chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (NEIGHBOUR,))
        self.assertNotIn(PASS_CHAT, self.slot)
        self.assertNotIn(PASS_CHAT, self.waiting)
        self.assertEqual(self.slot[NEIGHBOUR].message_id, 30,
                         "an unconsumed fallback in another room remains recoverable")

    async def test_terminal_notice_cleanup_failure_cannot_rearm_after_restart(self):
        import json

        owner = _event(20, owner=True, speaker="Егор", chat=PASS_CHAT)
        waiting = _event(21, speaker="Коля", chat=PASS_CHAT)
        self.put(owner, PASS_CHAT)
        self.put(waiting, PASS_CHAT)
        state_dir = self.root / "memory/.state"
        notices = state_dir / "notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            for event in (owner, waiting):
                self.assertTrue(core_notices.attach_group_wake_recovery(
                    PASS_CHAT, event.message_id, runner._wake_state(event)))
            with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                    patch.object(runner, "_under_tests", return_value=False), \
                    patch.object(runner, "_resolve_room_mode", return_value=("frozen", False)), \
                    patch.object(runner, "_note_room_mode_skip"), \
                    patch.object(runner, "_consume_pending_media"), \
                    patch.object(core_notices, "clear_chat",
                                 side_effect=RuntimeError("notice store unavailable")):
                self.assertEqual(runner._gate_group_wake_room_mode(
                    PASS_CHAT, PASS_CHAT, owner, where="cleanup failure"),
                    ("frozen", "closed"))
            self.assertNotIn(PASS_CHAT, self.slot)
            self.assertNotIn(PASS_CHAT, self.waiting)
            self.assertEqual(
                {row["message_id"] for row in core_notices.pending()
                 if isinstance(row.get("group_wake"), dict)}, {"20", "21"},
                "failed notice cleanup leaves the rows, so terminal evidence must outlive them")

            # Restart with the successfully written terminal registry but the old
            # notice rows still present. Reopening the room must not revive either ID.
            self.slot.clear()
            self.waiting.clear()
            with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm") as arm:
                chats = await runner._restore_group_wakes_after_restart()
            self.assertEqual(chats, ())
            arm.assert_not_called()
            durable = json.loads((state_dir / "group_wakes.json").read_text(encoding="utf-8"))
            self.assertEqual(durable.get("consumed", {}).get(PASS_CHAT), [20, 21])
            self.assertNotIn(PASS_CHAT, self.slot)
            self.assertNotIn(PASS_CHAT, self.waiting)

    async def test_terminal_snapshot_failure_retains_fallback_until_durable_close(self):
        owner = _event(20, owner=True, speaker="Егор", chat=PASS_CHAT)
        waiting = _event(21, speaker="Коля", chat=PASS_CHAT)
        self.put(owner, PASS_CHAT)
        self.put(waiting, PASS_CHAT)
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            for event in (owner, waiting):
                self.assertTrue(core_notices.attach_group_wake_recovery(
                    PASS_CHAT, event.message_id, runner._wake_state(event)))
            persisted = Mock(side_effect=(False, True))
            real_clear = core_notices.clear_chat

            def clear_after_snapshot(*args, **kwargs):
                self.assertEqual(persisted.call_count, 2,
                                 "fallback cleanup follows the successful terminal snapshot")
                return real_clear(*args, **kwargs)

            with patch.object(runner, "_persist_group_wake_state", persisted), \
                    patch.object(runner, "_resolve_room_mode", return_value=("dead", False)), \
                    patch.object(runner, "_note_room_mode_skip"), \
                    patch.object(runner, "_consume_pending_media"), \
                    patch.object(core_notices, "clear_chat", side_effect=clear_after_snapshot) as clear:
                runner._gate_group_wake_room_mode(
                    PASS_CHAT, PASS_CHAT, owner, where="failed close")
                self.assertEqual(
                    {row["message_id"] for row in core_notices.pending()
                     if isinstance(row.get("group_wake"), dict)}, {"20", "21"},
                    "failed terminal persistence retains every recovery copy")
                clear.assert_not_called()

                # Model the same terminal decision reached again after recovery.  The
                # failed in-memory close alone must not make its fallback disposable.
                self.slot[PASS_CHAT] = owner
                self.waiting[PASS_CHAT] = waiting
                runner._gate_group_wake_room_mode(
                    PASS_CHAT, PASS_CHAT, owner, where="durable close")
            clear.assert_called_once_with(PASS_CHAT, message_ids={20, 21})
            self.assertFalse([row for row in core_notices.pending()
                              if isinstance(row.get("group_wake"), dict)])

    async def test_a_newer_notice_revision_wins_over_its_stale_primary_snapshot(self):
        stale = replace(
            _event(10, text="старый текст", speaker="Алиса", chat=PASS_CHAT,
                   repair=("old-repair",)),
            epoch_snapshot={"anchor": "old", "envelope": {"blocks": []}},
        )
        self.put(stale, PASS_CHAT)
        state_dir = self.root / "memory/.state"
        notices = state_dir / "notices.json"
        event = _EditedEvent(10, "исправленный текст")
        edit_source = runner._edit_revision_source_id(
            10, event.message.edit_date, text="исправленный текст")
        with patch.object(core_notices, "STATE_FILE", notices):
            with patch.object(runner.bufstore, "STATE_DIR", state_dir):
                self.assertTrue(runner._persist_group_wake_state(force=True))

            def revised_snapshot(_chat, wake, **_kwargs):
                return replace(
                    wake, query="исправленный текст", inbound_text="исправленный текст",
                    speaker="Алиса Нов", context_snapshot="исправленная лента",
                    epoch_snapshot={"anchor": "fresh", "envelope": {"blocks": []}},
                    epoch_repair_ids=("fresh-repair",),
                )

            def corrected_fallback():
                return next(row for row in core_notices.pending()
                            if isinstance(row.get("group_wake"), dict))

            def assert_durable_before_arm(chat):
                self.assertEqual(chat, PASS_CHAT)
                self.assertEqual(corrected_fallback()["group_wake"]["inbound_text"],
                                 "исправленный текст")

            arm = Mock(side_effect=assert_durable_before_arm)
            # Drive the real production edit handler.  Its primary snapshot fails;
            # the corrected frozen wake must reach notice recovery before _arm/return.
            patchers = (
                patch.object(runner.bufstore, "STATE_DIR", state_dir),
                patch.object(runner, "_persist_group_wake_state_offloop",
                             AsyncMock(return_value=False)),
                patch.object(runner, "_build_refreshed_group_wake",
                             side_effect=revised_snapshot),
                patch.object(runner, "_group_archive_enabled", return_value=True),
                patch.object(runner.rooms, "is_allowed", return_value=True),
                patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
                patch.object(runner, "_known_forum", return_value=False),
                patch.object(runner.group_context, "latest_message", return_value=None),
                patch.object(runner.group_context, "observe_message", return_value=True),
                patch.object(runner, "_media_tag", return_value=""),
                patch.object(runner, "_record_life_message_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner, "_buffer_revision_source", return_value=""),
                patch.object(runner, "_life_source_persisted", return_value=False),
                patch.object(runner, "_replace_buffer_message"),
                patch.object(runner, "_note_inflight_edit", return_value=None),
                patch.object(runner.telegram_followups.LEDGER, "revise_response",
                             return_value=None),
                patch.object(runner.bufstore, "meta_update"),
                patch.object(runner.memory_life, "note_message_revision",
                             return_value={"matched": False}),
                patch.object(runner, "_sync_buffer_from_hot", return_value=False),
                patch.object(runner, "_revise_recent_message"),
                patch.object(runner, "_arm", arm),
            )
            with contextlib.ExitStack() as stack:
                for patcher in patchers:
                    stack.enter_context(patcher)
                await runner.on_edited(event)
            arm.assert_called_once_with(PASS_CHAT)
            fallback = corrected_fallback()
            self.assertEqual(fallback["group_wake"]["inbound_text"], "исправленный текст")
            self.assertEqual(fallback["group_wake"]["revision_source_id"], edit_source)

            self.slot.clear()
            self.waiting.clear()
            with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm"):
                chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (PASS_CHAT,))
        restored = self.slot[PASS_CHAT]
        self.assertEqual(restored.inbound_text, "исправленный текст")
        self.assertEqual(restored.speaker, "Алиса Нов")
        self.assertEqual(restored.context_snapshot, "исправленная лента")
        self.assertEqual(restored.epoch_snapshot["anchor"], "fresh")
        self.assertEqual(restored.epoch_repair_ids, ("fresh-repair",))
        self.assertEqual(getattr(restored, "revision_source_id", None), edit_source)

    async def test_same_id_revision_during_notice_attach_is_the_durable_fallback(self):
        import threading

        stale = _event(10, text="старый текст", speaker="Алиса", chat=PASS_CHAT)
        self.put(stale, PASS_CHAT)
        state_dir = self.root / "memory/.state"
        notices = state_dir / "notices.json"
        edit_source = "10:edit:2026-11-30T22:00:00Z:during-attach"
        with patch.object(core_notices, "STATE_FILE", notices):
            with patch.object(runner.bufstore, "STATE_DIR", state_dir):
                self.assertTrue(runner._persist_group_wake_state(force=True))
            entered = threading.Event()
            release = threading.Event()
            attached_texts = []
            real_attach = core_notices.attach_group_wake_recovery

            def controlled_attach(chat, mid, state):
                attached_texts.append(state["inbound_text"])
                if len(attached_texts) == 1:
                    entered.set()
                    self.assertTrue(release.wait(2.0), "blocked attach was not released")
                return real_attach(chat, mid, state)

            def revised_snapshot(_chat, wake, **_kwargs):
                return replace(
                    wake, query="исправленный текст", inbound_text="исправленный текст",
                    speaker="Алиса Нов", context_snapshot="исправленная лента",
                )

            with patch.object(core_notices, "attach_group_wake_recovery",
                              side_effect=controlled_attach):
                recovery = asyncio.create_task(
                    runner._ensure_pending_group_wake_recovery(PASS_CHAT))
                self.assertTrue(await asyncio.to_thread(entered.wait, 2.0))
                # The same Telegram id is replaced by a new immutable revision while
                # the first attach awaits.  Primary persistence succeeds for this edit.
                with patch.object(runner, "_persist_group_wake_state_offloop",
                                  AsyncMock(return_value=True)), \
                        patch.object(runner, "_build_refreshed_group_wake",
                                     side_effect=revised_snapshot):
                    self.assertTrue(await runner._refresh_group_wake_context_offloop(
                        PASS_CHAT, message_id=10, query="исправленный текст",
                        author="Алиса Нов", source_id=edit_source))
                release.set()
                self.assertTrue(await asyncio.wait_for(recovery, timeout=2.0))
            self.assertEqual(attached_texts, ["старый текст", "исправленный текст"])
            fallback = next(row for row in core_notices.pending()
                            if isinstance(row.get("group_wake"), dict))
            self.assertEqual(fallback["group_wake"]["inbound_text"], "исправленный текст")
            self.assertEqual(fallback["group_wake"]["revision_source_id"], edit_source)

            self.slot.clear()
            self.waiting.clear()
            with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm"):
                chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (PASS_CHAT,))
        restored = self.slot[PASS_CHAT]
        self.assertEqual(restored.inbound_text, "исправленный текст")
        self.assertEqual(restored.speaker, "Алиса Нов")
        self.assertEqual(restored.context_snapshot, "исправленная лента")
        self.assertEqual(restored.revision_source_id, edit_source)

    async def test_same_second_notice_revision_keeps_durable_admission_order_after_restart(self):
        import json

        original = _event(10, text="исходный текст", chat=PASS_CHAT)
        self.put(original, PASS_CHAT)
        state_dir = self.root / "memory/.state"
        notices = state_dir / "notices.json"
        revision_orders = {}
        reception_orders = {}
        real_persist = runner._persist_group_wake_state_offloop
        persist_calls = 0

        async def fail_second_primary():
            nonlocal persist_calls
            persist_calls += 1
            if persist_calls == 1:
                return await real_persist(force=True)
            return False

        def revised_snapshot(_chat, wake, **kwargs):
            query = str(kwargs.get("query") or "")
            return replace(
                wake, query=query, inbound_text=query,
                speaker="Алиса Нов", context_snapshot=f"лента: {query}",
                epoch_snapshot={"anchor": query, "envelope": {"blocks": []}},
            )

        first = _EditedEvent(10, "первая правка")
        second = _EditedEvent(10, "вторая правка")
        self.assertEqual(first.message.edit_date, second.message.edit_date)
        first_source = runner._edit_revision_source_id(
            10, first.message.edit_date, text="первая правка")
        second_source = runner._edit_revision_source_id(
            10, second.message.edit_date, text="вторая правка")
        self.assertNotEqual(first_source, second_source)
        patchers = (
            patch.object(core_notices, "STATE_FILE", notices),
            patch.object(runner.bufstore, "STATE_DIR", state_dir),
            patch.object(runner, "_revision_order_by_chat_source", revision_orders),
            patch.object(runner, "_revision_reception_orders", reception_orders),
            patch.object(runner, "_revision_reception_counter", 0),
            patch.object(runner, "_persist_group_wake_state_offloop",
                         side_effect=fail_second_primary),
            patch.object(runner, "_build_refreshed_group_wake",
                         side_effect=revised_snapshot),
            patch.object(runner, "_group_archive_enabled", return_value=True),
            patch.object(runner.rooms, "is_allowed", return_value=True),
            patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
            patch.object(runner, "_known_forum", return_value=False),
            patch.object(runner.group_context, "latest_message", return_value=None),
            patch.object(runner.group_context, "observe_message", return_value=True),
            patch.object(runner, "_media_tag", return_value=""),
            patch.object(runner, "_record_life_message_offloop",
                         AsyncMock(return_value=True)),
            patch.object(runner, "_buffer_revision_source", return_value=""),
            patch.object(runner, "_life_source_persisted", return_value=False),
            patch.object(runner, "_replace_buffer_message"),
            patch.object(runner, "_note_inflight_edit", return_value=None),
            patch.object(runner.telegram_followups.LEDGER, "revise_response",
                         return_value=None),
            patch.object(runner.bufstore, "meta_update"),
            patch.object(runner.memory_life, "note_message_revision",
                         return_value={"matched": False}),
            patch.object(runner, "_sync_buffer_from_hot", return_value=False),
            patch.object(runner, "_revise_recent_message"),
            patch.object(runner, "_arm"),
        )
        with contextlib.ExitStack() as stack:
            for patcher in patchers:
                stack.enter_context(patcher)
            # The first edit reaches the primary snapshot.  The later same-second
            # edit fails only that snapshot and therefore lives in notice recovery.
            await runner.on_edited(first)
            await runner.on_edited(second)
            primary = json.loads((state_dir / "group_wakes.json").read_text(
                encoding="utf-8"))["current"][PASS_CHAT]
            fallback = next(row for row in core_notices.pending()
                            if isinstance(row.get("group_wake"), dict))
            self.assertEqual(primary["revision_source_id"], first_source)
            self.assertEqual(fallback["group_wake"]["revision_source_id"], second_source)
            self.assertGreater(revision_orders[(PASS_CHAT, second_source)],
                               revision_orders[(PASS_CHAT, first_source)])

            # A restart loses every process-local tie breaker.  Durable admission
            # order, not payload ordering or notice write time, must still select
            # the second edit over the older primary snapshot.
            self.slot.clear()
            self.waiting.clear()
            revision_orders.clear()
            reception_orders.clear()
            with patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm"):
                chats = await runner._restore_group_wakes_after_restart()
                self.assertGreaterEqual(
                    runner._revision_reception_counter, 2,
                    "new post-restart edits must number above restored durable evidence")
        self.assertEqual(chats, (PASS_CHAT,))
        restored = self.slot[PASS_CHAT]
        self.assertEqual(restored.inbound_text, "вторая правка")
        self.assertEqual(restored.speaker, "Алиса Нов")
        self.assertEqual(restored.context_snapshot, "лента: вторая правка")
        self.assertEqual(restored.epoch_snapshot["anchor"], "вторая правка")
        self.assertEqual(restored.revision_source_id, second_source)

    async def test_stale_same_second_edit_redelivery_after_restart_cannot_rewrite_live_state(self):
        """A replay keeps its old durable order; it is not a fresh reception."""

        second = _EditedEvent(10, "вторая правка")
        first = _EditedEvent(10, "первая правка")
        second_source = runner._edit_revision_source_id(
            10, second.message.edit_date, text="вторая правка")
        first_source = runner._edit_revision_source_id(
            10, first.message.edit_date, text="первая правка")
        restored = replace(
            _event(10, text="вторая правка", speaker="Алиса Нов", chat=PASS_CHAT),
            revision_source_id=second_source, revision_order=2,
            context_snapshot="лента: вторая правка",
        )
        self.put(restored, PASS_CHAT)
        buf = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        source_ids = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        buf[PASS_CHAT].append("Алиса Нов: вторая правка")
        source_ids[PASS_CHAT].append(second_source)

        def historical_rows(*, where=None, **_kwargs):
            row = {"kind": "conversation_message", "chat_id": PASS_CHAT,
                   "source_id": first_source, "meta": {"revision_order": 1}}
            return [row] if where is None or where(row) else []

        patchers = (
            patch.object(runner, "_buf", buf),
            patch.object(runner, "_buffer_message_ids", source_ids),
            patch.object(runner, "_revision_order_by_chat_source", {}),
            patch.object(runner, "_revision_reception_orders", {}),
            # A restarted process may already have assigned several new orders.
            # The old source must recover order=1 instead of masquerading as new.
            patch.object(runner, "_revision_reception_counter", 7),
            patch.object(runner, "_INFLIGHT_NEW_MESSAGES", {}),
            patch.object(runner.memory_life, "iter_events", side_effect=historical_rows),
            patch.object(runner, "_group_archive_enabled", return_value=True),
            patch.object(runner.rooms, "is_allowed", return_value=True),
            patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
            patch.object(runner, "_known_forum", return_value=False),
            patch.object(runner.group_context, "latest_message", return_value=None),
            patch.object(runner, "_media_tag", return_value=""),
            patch.object(runner, "_record_life_message_offloop", AsyncMock(return_value=True)),
            patch.object(runner, "_life_source_persisted", return_value=False),
            patch.object(runner, "_persist_group_wake_state_offloop", AsyncMock(return_value=True)),
            patch.object(runner, "_build_refreshed_group_wake", side_effect=lambda _c, w, **_k: w),
            patch.object(runner.telegram_followups.LEDGER, "revise_response", return_value=None),
            patch.object(runner.bufstore, "meta_update"),
            patch.object(runner.memory_life, "note_message_revision",
                         return_value={"matched": False}),
            patch.object(runner, "_sync_buffer_from_hot", return_value=False),
            patch.object(runner, "_revise_recent_message"),
            patch.object(runner, "_arm"),
        )
        with contextlib.ExitStack() as stack:
            for patcher in patchers:
                stack.enter_context(patcher)
            await runner.on_edited(first)
        self.assertEqual(list(buf[PASS_CHAT]), ["Алиса Нов: вторая правка"])
        self.assertEqual(list(source_ids[PASS_CHAT]), [second_source])
        current = self.slot[PASS_CHAT]
        self.assertEqual(current.inbound_text, "вторая правка")
        self.assertEqual(current.revision_source_id, second_source)
        self.assertEqual(current.revision_order, 2)

    async def test_stale_edit_recovers_order_from_group_archive_without_life_row(self):
        """A failed life write does not turn an archived old edit into a new one."""

        second = _EditedEvent(10, "вторая правка")
        first = _EditedEvent(10, "первая правка")
        second_source = runner._edit_revision_source_id(
            10, second.message.edit_date, text="вторая правка")
        first_source = runner._edit_revision_source_id(
            10, first.message.edit_date, text="первая правка")
        self.put(replace(
            _event(10, text="вторая правка", speaker="Алиса Нов", chat=PASS_CHAT),
            revision_source_id=second_source, revision_order=2,
            context_snapshot="лента: вторая правка",
        ), PASS_CHAT)
        buf = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        source_ids = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        buf[PASS_CHAT].append("Алиса Нов: вторая правка")
        source_ids[PASS_CHAT].append(second_source)
        archived = {
            "message_id": 10, "revision_order": 1,
            "life_source": {"source_id": first_source, "direction": "in",
                            "line": "Алиса Нов: первая правка"},
        }
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(runner, "_buf", buf),
                patch.object(runner, "_buffer_message_ids", source_ids),
                patch.object(runner, "_revision_order_by_chat_source", {}),
                patch.object(runner, "_revision_reception_orders", {}),
                patch.object(runner, "_revision_reception_counter", 7),
                patch.object(runner, "_INFLIGHT_NEW_MESSAGES", {}),
                patch.object(runner.memory_life, "iter_events", return_value=[]),
                patch.object(runner.group_context, "iter_records", return_value=[archived]),
                patch.object(runner, "_group_archive_enabled", return_value=True),
                patch.object(runner.rooms, "is_allowed", return_value=True),
                patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
                patch.object(runner, "_known_forum", return_value=False),
                patch.object(runner.group_context, "latest_message", return_value=None),
                patch.object(runner, "_media_tag", return_value=""),
                patch.object(runner, "_record_life_message_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner, "_life_source_persisted", return_value=False),
                patch.object(runner, "_persist_group_wake_state_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner.telegram_followups.LEDGER, "revise_response",
                             return_value=None),
                patch.object(runner.bufstore, "meta_update"),
                patch.object(runner.memory_life, "note_message_revision",
                             return_value={"matched": False}),
                patch.object(runner, "_sync_buffer_from_hot", return_value=False),
                patch.object(runner, "_revise_recent_message"),
                patch.object(runner, "_arm"),
            ):
                stack.enter_context(patcher)
            observe = stack.enter_context(patch.object(
                runner.group_context, "observe_message", return_value=True))
            await runner.on_edited(first)
        self.assertEqual(observe.call_args.kwargs["revision_order"], 1)
        self.assertEqual(list(buf[PASS_CHAT]), ["Алиса Нов: вторая правка"])
        self.assertEqual(list(source_ids[PASS_CHAT]), [second_source])
        current = self.slot[PASS_CHAT]
        self.assertEqual(current.inbound_text, "вторая правка")
        self.assertEqual(current.revision_source_id, second_source)
        self.assertEqual(current.revision_order, 2)

    async def test_edit_order_read_failure_fails_closed_and_real_redelivery_recovers(self):
        """An unreadable order source is not proof that an old edit is new."""

        second = _EditedEvent(10, "вторая правка")
        first = _EditedEvent(10, "первая правка")
        second_source = runner._edit_revision_source_id(
            10, second.message.edit_date, text="вторая правка")
        first_source = runner._edit_revision_source_id(
            10, first.message.edit_date, text="первая правка")
        self.put(replace(
            _event(10, text="вторая правка", speaker="Алиса Нов", chat=PASS_CHAT),
            revision_source_id=second_source, revision_order=2,
            context_snapshot="лента: вторая правка",
        ), PASS_CHAT)
        buf = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        source_ids = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        buf[PASS_CHAT].append("Алиса Нов: вторая правка")
        source_ids[PASS_CHAT].append(second_source)
        lookups = 0
        archive_lookups = 0

        def flaky_rows(*, where=None, **_kwargs):
            nonlocal lookups
            lookups += 1
            if lookups == 1:
                raise OSError("synthetic durable read failure")
            if lookups == 2:
                return []
            row = {"kind": "conversation_message", "chat_id": PASS_CHAT,
                   "source_id": first_source, "meta": {"revision_order": 1}}
            return [row] if where is None or where(row) else []

        def flaky_archive(*_args, **_kwargs):
            nonlocal archive_lookups
            archive_lookups += 1
            raise OSError("synthetic group archive read failure")

        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(runner, "_buf", buf),
                patch.object(runner, "_buffer_message_ids", source_ids),
                patch.object(runner, "_revision_order_by_chat_source", {}),
                patch.object(runner, "_revision_reception_orders", {}),
                patch.object(runner, "_revision_reception_counter", 7),
                patch.object(runner, "_INFLIGHT_NEW_MESSAGES", {}),
                patch.object(runner.memory_life, "iter_events", side_effect=flaky_rows),
                patch.object(runner.group_context, "iter_records",
                             side_effect=flaky_archive),
                patch.object(runner, "_group_archive_enabled", return_value=True),
                patch.object(runner.rooms, "is_allowed", return_value=True),
                patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
                patch.object(runner, "_known_forum", return_value=False),
                patch.object(runner.group_context, "latest_message", return_value=None),
                patch.object(runner, "_media_tag", return_value=""),
                patch.object(runner, "_life_source_persisted", return_value=False),
                patch.object(runner, "_persist_group_wake_state_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner.telegram_followups.LEDGER, "revise_response",
                             return_value=None),
                patch.object(runner.bufstore, "meta_update"),
                patch.object(runner.memory_life, "note_message_revision",
                             return_value={"matched": False}),
                patch.object(runner, "_sync_buffer_from_hot", return_value=False),
                patch.object(runner, "_revise_recent_message"),
            ):
                stack.enter_context(patcher)
            observe = stack.enter_context(patch.object(
                runner.group_context, "observe_message", return_value=True))
            life = stack.enter_context(patch.object(
                runner, "_record_life_message_offloop", AsyncMock(return_value=True)))
            arm = stack.enter_context(patch.object(runner, "_arm"))
            with self.assertRaises(OSError):
                await runner.on_edited(first)
            observe.assert_not_called()
            life.assert_not_awaited()
            arm.assert_not_called()
            self.assertEqual(list(buf[PASS_CHAT]), ["Алиса Нов: вторая правка"])
            self.assertEqual(self.slot[PASS_CHAT].revision_source_id, second_source)

            # Life is readable but empty; the archive read failure is still unknown
            # provenance, not confirmation that this historical payload is fresh.
            with self.assertRaises(OSError):
                await runner.on_edited(first)
            observe.assert_not_called()
            life.assert_not_awaited()
            arm.assert_not_called()
            self.assertEqual(list(buf[PASS_CHAT]), ["Алиса Нов: вторая правка"])
            self.assertEqual(self.slot[PASS_CHAT].revision_source_id, second_source)

            # No fake success is cached: a real Telegram retry rereads durable order.
            await runner.on_edited(first)
        self.assertEqual(lookups, 3)
        self.assertEqual(archive_lookups, 1)
        self.assertEqual(observe.call_args.kwargs["revision_order"], 1)
        life.assert_awaited_once()
        arm.assert_not_called()
        self.assertEqual(list(buf[PASS_CHAT]), ["Алиса Нов: вторая правка"])
        self.assertEqual(list(source_ids[PASS_CHAT]), [second_source])
        current = self.slot[PASS_CHAT]
        self.assertEqual(current.inbound_text, "вторая правка")
        self.assertEqual(current.revision_source_id, second_source)
        self.assertEqual(current.revision_order, 2)

    async def test_genuinely_new_post_restart_edit_gets_later_order_and_is_admitted(self):
        """Confirmed absence in both durable sources still admits a fresh edit."""

        second = _EditedEvent(10, "вторая правка")
        third = _EditedEvent(10, "третья правка")
        self.assertEqual(second.message.edit_date, third.message.edit_date)
        second_source = runner._edit_revision_source_id(
            10, second.message.edit_date, text="вторая правка")
        third_source = runner._edit_revision_source_id(
            10, third.message.edit_date, text="третья правка")
        self.put(replace(
            _event(10, text="вторая правка", speaker="Алиса Нов", chat=PASS_CHAT),
            revision_source_id=second_source, revision_order=2,
            context_snapshot="лента: вторая правка",
        ), PASS_CHAT)
        buf = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        source_ids = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        buf[PASS_CHAT].append("Алиса Нов: вторая правка")
        source_ids[PASS_CHAT].append(second_source)
        revision_orders = {second_source: 2}

        def revised_snapshot(_chat, wake, **kwargs):
            query = str(kwargs.get("query") or "")
            return replace(wake, query=query, inbound_text=query,
                           context_snapshot=f"лента: {query}")

        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(runner, "_buf", buf),
                patch.object(runner, "_buffer_message_ids", source_ids),
                patch.object(runner, "_revision_order_by_chat_source", revision_orders),
                patch.object(runner, "_revision_reception_orders", {}),
                patch.object(runner, "_revision_reception_counter", 2),
                patch.object(runner, "_INFLIGHT_NEW_MESSAGES", {}),
                patch.object(runner.memory_life, "iter_events", return_value=[]),
                patch.object(runner.group_context, "iter_records", return_value=[]),
                patch.object(runner, "_group_archive_enabled", return_value=True),
                patch.object(runner.rooms, "is_allowed", return_value=True),
                patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
                patch.object(runner, "_known_forum", return_value=False),
                patch.object(runner.group_context, "latest_message", return_value=None),
                patch.object(runner, "_media_tag", return_value=""),
                patch.object(runner, "_life_source_persisted", return_value=False),
                patch.object(runner, "_persist_group_wake_state_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner, "_build_refreshed_group_wake",
                             side_effect=revised_snapshot),
                patch.object(runner.telegram_followups.LEDGER, "revise_response",
                             return_value=None),
                patch.object(runner.bufstore, "meta_update"),
                patch.object(runner.memory_life, "note_message_revision",
                             return_value={"matched": False}),
                patch.object(runner, "_sync_buffer_from_hot", return_value=False),
                patch.object(runner, "_revise_recent_message"),
                patch.object(runner, "_note_inflight_edit", return_value=None),
            ):
                stack.enter_context(patcher)
            observe = stack.enter_context(patch.object(
                runner.group_context, "observe_message", return_value=True))
            life = stack.enter_context(patch.object(
                runner, "_record_life_message_offloop", AsyncMock(return_value=True)))
            arm = stack.enter_context(patch.object(runner, "_arm"))
            await runner.on_edited(third)
        new_order = observe.call_args.kwargs["revision_order"]
        self.assertEqual(new_order, 3)
        self.assertGreater(new_order, 2)
        self.assertEqual(life.call_args.kwargs["revision_order"], new_order)
        arm.assert_called_once_with(PASS_CHAT)
        self.assertEqual(list(source_ids[PASS_CHAT]), [third_source])
        self.assertIn("третья правка", buf[PASS_CHAT][-1])
        current = self.slot[PASS_CHAT]
        self.assertEqual(current.inbound_text, "третья правка")
        self.assertEqual(current.revision_source_id, third_source)
        self.assertEqual(current.revision_order, new_order)

    def test_life_reader_io_and_corruption_fail_closed_for_edit_order(self):
        """The production JSONL reader must not turn damage into absence."""

        events = self.root / "memory/life/events"
        events.mkdir(parents=True)
        path = events / "2026-12-01.jsonl"
        path.write_text('{"kind":"conversation_message"}\n', encoding="utf-8")
        source = "10:edit:1700000000:abc"
        with patch.object(runner.memory_life, "EVENTS_DIR", events), \
                patch.dict(runner.os.environ, {"PRAXIS_EVENTS_CACHE": "off"}), \
                patch.object(Path, "open", side_effect=OSError("synthetic life open failure")):
            with self.assertRaises(OSError):
                runner._persisted_revision_order(PASS_CHAT, 10, source)

        path.write_text('{"kind":"conversation_message",broken\n', encoding="utf-8")
        with patch.object(runner.memory_life, "EVENTS_DIR", events), \
                patch.dict(runner.os.environ, {"PRAXIS_EVENTS_CACHE": "off"}):
            with self.assertRaises(ValueError):
                runner._persisted_revision_order(PASS_CHAT, 10, source)

    def test_life_events_directory_failure_fails_closed_for_edit_order(self):
        """A broken events directory is unknown evidence, not an empty journal."""

        missing = self.root / "events-absent"
        with patch.object(runner.memory_life, "EVENTS_DIR", missing):
            self.assertEqual(runner.memory_life.iter_events(strict=True), [])

        loop = self.root / "events-loop"
        loop.symlink_to(loop)
        source = "10:edit:1700000000:abc"
        with patch.object(runner.memory_life, "EVENTS_DIR", loop):
            with self.assertRaises(OSError):
                runner._persisted_revision_order(PASS_CHAT, 10, source)
            self.assertEqual(runner.memory_life.iter_events(), [])

        events = self.root / "memory/life/events"
        events.mkdir(parents=True)
        with patch.object(runner.memory_life, "EVENTS_DIR", events), \
                patch.object(runner.memory_life.os, "scandir",
                             side_effect=OSError("synthetic events scandir failure")):
            with self.assertRaises(OSError):
                runner._persisted_revision_order(PASS_CHAT, 10, source)
            self.assertEqual(runner.memory_life.iter_events(), [])

    def test_group_archive_reader_io_and_corruption_fail_closed_for_edit_order(self):
        """The archive fallback itself must distinguish damage from no row."""

        events = self.root / "memory/life/events"
        events.mkdir(parents=True)
        archive = self.root / "memory/groups/room/archive.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_text('{"message_id": 10}\n', encoding="utf-8")
        source = "10:edit:1700000000:abc"
        with patch.object(runner.memory_life, "EVENTS_DIR", events), \
                patch.object(runner.group_context, "archive_path", return_value=archive), \
                patch.object(Path, "open", side_effect=OSError("synthetic archive open failure")):
            with self.assertRaises(OSError):
                runner._persisted_revision_order(PASS_CHAT, 10, source, peer_id=PASS_CHAT)

        archive.write_text('{"message_id": 10,broken\n', encoding="utf-8")
        with patch.object(runner.memory_life, "EVENTS_DIR", events), \
                patch.object(runner.group_context, "archive_path", return_value=archive):
            with self.assertRaises(ValueError):
                runner._persisted_revision_order(PASS_CHAT, 10, source, peer_id=PASS_CHAT)

    async def test_restart_rehydrates_waiting_order_and_admits_a_newer_edit(self):
        """Current and waiting wakes jointly determine the next reception order."""

        current_edit = _EditedEvent(10, "правка владельца")
        old_waiting = _EditedEvent(11, "старая правка")
        new_waiting = _EditedEvent(11, "новая правка")
        current_source = runner._edit_revision_source_id(
            10, current_edit.message.edit_date, text="правка владельца")
        waiting_source = runner._edit_revision_source_id(
            11, old_waiting.message.edit_date, text="старая правка")
        new_source = runner._edit_revision_source_id(
            11, new_waiting.message.edit_date, text="новая правка")
        restored = {
            "current": {PASS_CHAT: replace(
                _event(10, owner=True, speaker="Егор", chat=PASS_CHAT),
                revision_source_id=current_source, revision_order=2)},
            "waiting": {PASS_CHAT: replace(
                _event(11, text="старая правка", chat=PASS_CHAT),
                revision_source_id=waiting_source, revision_order=5)},
        }
        revision_orders = {}
        with patch.object(runner, "_read_group_wake_state", return_value=restored), \
                patch.object(runner, "_notice_group_wake_recovery", return_value=()), \
                patch.object(runner.group_context, "latest_message", return_value=None), \
                patch.object(runner, "_revision_order_by_chat_source", revision_orders), \
                patch.object(runner, "_revision_reception_orders", {}), \
                patch.object(runner, "_revision_reception_counter", 0), \
                patch.object(runner, "_meta", {}), \
                patch.object(runner, "_room_policy_for_state", return_value={}), \
                patch.object(runner, "_route_from_state",
                             return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                patch.object(runner, "_arm"):
            chats = await runner._restore_group_wakes_after_restart()
            self.assertEqual(chats, (PASS_CHAT,))
            self.assertEqual(runner._revision_reception_counter, 5)
            self.assertEqual(revision_orders[(PASS_CHAT, current_source)], 2)
            self.assertEqual(revision_orders[(PASS_CHAT, waiting_source)], 5)

        buf = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        source_ids = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        buf[PASS_CHAT].append("Алиса: старая правка")
        source_ids[PASS_CHAT].append(waiting_source)
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(runner, "_buf", buf),
                patch.object(runner, "_buffer_message_ids", source_ids),
                patch.object(runner, "_revision_order_by_chat_source", revision_orders),
                patch.object(runner, "_revision_reception_orders", {}),
                patch.object(runner, "_revision_reception_counter", 5),
                patch.object(runner, "_INFLIGHT_NEW_MESSAGES", {}),
                patch.object(runner.memory_life, "iter_events", return_value=[]),
                patch.object(runner.group_context, "iter_records", return_value=[]),
                patch.object(runner, "_group_archive_enabled", return_value=True),
                patch.object(runner.rooms, "is_allowed", return_value=True),
                patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
                patch.object(runner, "_known_forum", return_value=False),
                patch.object(runner.group_context, "latest_message", return_value=None),
                patch.object(runner, "_media_tag", return_value=""),
                patch.object(runner, "_record_life_message_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner, "_life_source_persisted", return_value=False),
                patch.object(runner, "_persist_group_wake_state_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner.telegram_followups.LEDGER, "revise_response",
                             return_value=None),
                patch.object(runner.bufstore, "meta_update"),
                patch.object(runner.memory_life, "note_message_revision",
                             return_value={"matched": False}),
                patch.object(runner, "_sync_buffer_from_hot", return_value=False),
                patch.object(runner, "_revise_recent_message"),
                patch.object(runner, "_note_inflight_edit", return_value=None),
                patch.object(runner, "_arm"),
            ):
                stack.enter_context(patcher)
            observe = stack.enter_context(patch.object(
                runner.group_context, "observe_message", return_value=True))
            await runner.on_edited(new_waiting)
        self.assertEqual(observe.call_args.kwargs["revision_order"], 6)
        self.assertEqual(list(source_ids[PASS_CHAT]), [new_source])
        self.assertEqual(self.waiting[PASS_CHAT].inbound_text, "новая правка")
        self.assertEqual(self.waiting[PASS_CHAT].revision_order, 6)

    async def test_a_malformed_notice_cannot_abort_startup_or_hide_valid_recovery(self):
        wake = _event(11, text="действительный вопрос", chat=PASS_CHAT)
        notices = self.root / "memory/.state/notices.json"
        with patch.object(core_notices, "STATE_FILE", notices):
            core_notices.note_incoming(
                kind="mention", chat_id=PASS_CHAT, chat_title="room", who="Алиса",
                message_id=11, gist="действительный вопрос", private=False, ts=time.time())
            self.assertTrue(core_notices.attach_group_wake_recovery(
                PASS_CHAT, 11, runner._wake_state(wake)))
            import json
            data = json.loads(notices.read_text(encoding="utf-8"))
            data["items"].insert(0, {
                "id": "malformed", "kind": "mention", "ts": "bad",
                "chat_id": PASS_CHAT, "message_id": "10",
                "group_wake": runner._wake_state(_event(10, chat=PASS_CHAT)),
            })
            notices.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            with patch.object(runner.bufstore, "STATE_DIR", self.root / "memory/.state"), \
                    patch.object(runner, "_meta", {}), \
                    patch.object(runner, "_room_policy_for_state", return_value={}), \
                    patch.object(runner, "_route_from_state",
                                 return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                    patch.object(runner, "_arm"):
                chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (PASS_CHAT,))
        self.assertEqual(self.slot[PASS_CHAT].message_id, 11)
        self.assertEqual(self.slot[PASS_CHAT].inbound_text, "действительный вопрос")

    async def test_an_older_snapshot_write_cannot_overtake_a_newer_one(self):
        import threading
        state_dir = self.root / "memory/.state"
        self.put(_event(10))
        old_entered = threading.Event()
        release_old = threading.Event()
        real_write = runner._write_group_wake_state

        def controlled_write(data):
            current = data.get("current", {}).get(PLACE, {})
            if current.get("message_id") == 10:
                old_entered.set()
                self.assertTrue(release_old.wait(2.0), "старому писателю дали продолжиться")
            return real_write(data)

        with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                patch.object(runner, "_under_tests", return_value=False), \
                patch.object(runner, "_write_group_wake_state", side_effect=controlled_write):
            old = asyncio.create_task(runner._persist_group_wake_state_offloop())
            self.assertTrue(await asyncio.to_thread(old_entered.wait, 2.0))
            self.slot[PLACE] = _event(11)
            self.assertTrue(await runner._persist_group_wake_state_offloop())
            release_old.set()
            await old
        import json
        data = json.loads((state_dir / "group_wakes.json").read_text(encoding="utf-8"))
        self.assertEqual(data["current"][PLACE]["message_id"], 11,
                         "поздний старый writer не откатывает более новый snapshot")

    async def test_legacy_or_unknown_revision_provenance_keeps_primary_deterministically(self):
        for primary_source, fallback_source in (("", ""), ("10", ""), ("", "10"), ("10", "10")):
            with self.subTest(primary=primary_source, fallback=fallback_source):
                primary = replace(
                    _event(10, text="durable primary", chat=PASS_CHAT),
                    revision_source_id=primary_source,
                )
                fallback = replace(
                    _event(10, text="unranked fallback", chat=PASS_CHAT),
                    revision_source_id=fallback_source,
                )
                restored = {"current": {PASS_CHAT: primary}, "waiting": {}, "consumed": {}}
                with patch.object(runner, "_buffer_revision_source", return_value=""), \
                        patch.object(runner.group_context, "latest_message", return_value={}), \
                        patch.object(runner, "_route_from_state",
                                     return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)):
                    runner._merge_restored_group_wakes(
                        restored, extra_events=((PASS_CHAT, fallback),))
                self.assertEqual(self.slot[PASS_CHAT].inbound_text, "durable primary")
                self.assertEqual(self.slot[PASS_CHAT].revision_source_id, primary_source)
                self.slot.clear()
                self.waiting.clear()

    async def test_same_id_live_revision_cannot_be_overtaken_by_recovery(self):
        import threading

        state_dir = self.root / "memory/.state"
        restored = replace(
            _event(10, text="stale recovered", chat=PASS_CHAT),
            revision_source_id="10",
        )
        live_versions = (
            replace(_event(10, text="live same-id admission", chat=PASS_CHAT),
                    revision_source_id="10"),
            replace(_event(10, text="live same-id edit", chat=PASS_CHAT),
                    revision_source_id="10:edit:2026-12-01T01:00:00Z:live"),
        )
        for live in live_versions:
            with self.subTest(live=live.inbound_text):
                self.slot[PASS_CHAT] = restored
                with patch.object(runner.bufstore, "STATE_DIR", state_dir):
                    self.assertTrue(runner._persist_group_wake_state(force=True))
                self.slot.clear()
                self.waiting.clear()
                entered = threading.Event()
                release = threading.Event()

                def blocked_notice_read():
                    entered.set()
                    self.assertTrue(release.wait(2.0), "recovery read was released")
                    return ()

                with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                        patch.object(runner, "_notice_group_wake_recovery",
                                     side_effect=blocked_notice_read), \
                        patch.object(runner, "_buffer_revision_source", return_value=""), \
                        patch.object(runner.group_context, "latest_message", return_value={}), \
                        patch.object(runner, "_meta", {}), \
                        patch.object(runner, "_room_policy_for_state", return_value={}), \
                        patch.object(runner, "_route_from_state",
                                     return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)), \
                        patch.object(runner, "_arm"):
                    recovery = asyncio.create_task(runner._restore_group_wakes_after_restart())
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2.0))
                    # The live handler advances the very same Telegram id while the
                    # recovery read is yielded. Equal/legacy evidence keeps live too.
                    self.put(live, PASS_CHAT)
                    release.set()
                    await recovery
                self.assertEqual(self.slot[PASS_CHAT].inbound_text, live.inbound_text)
                self.assertEqual(self.slot[PASS_CHAT].revision_source_id,
                                 live.revision_source_id)
                self.slot.clear()
                self.waiting.clear()

    async def test_live_edit_waits_for_restart_order_rehydration(self):
        """A genuinely new edit must not capture order 1 below restored order 5."""

        import threading

        old_waiting = _EditedEvent(11, "старая правка")
        new_waiting = _EditedEvent(11, "новая правка")
        old_source = runner._edit_revision_source_id(
            11, old_waiting.message.edit_date, text="старая правка")
        restored = {
            "current": {},
            "waiting": {PASS_CHAT: replace(
                _event(11, text="старая правка", chat=PASS_CHAT),
                revision_source_id=old_source, revision_order=5)},
            "consumed": {},
        }
        entered = threading.Event()
        release = threading.Event()
        recovery_ready = asyncio.Event()

        def blocked_notice_read():
            entered.set()
            self.assertTrue(release.wait(2.0), "recovery read was released")
            return ()

        buf = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        source_ids = defaultdict(lambda: deque(maxlen=runner.BUF_MAXLEN))
        buf[PASS_CHAT].append("Алиса: старая правка")
        source_ids[PASS_CHAT].append(old_source)
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(runner, "_read_group_wake_state", return_value=restored),
                patch.object(runner, "_notice_group_wake_recovery",
                             side_effect=blocked_notice_read),
                patch.object(runner, "_GROUP_WAKE_RECOVERY_DONE", recovery_ready,
                             create=True),
                patch.object(runner, "_buf", buf),
                patch.object(runner, "_buffer_message_ids", source_ids),
                patch.object(runner, "_revision_order_by_chat_source", {}),
                patch.object(runner, "_revision_reception_orders", {}),
                patch.object(runner, "_revision_reception_counter", 0),
                patch.object(runner, "_INFLIGHT_NEW_MESSAGES", {}),
                patch.object(runner.memory_life, "iter_events", return_value=[]),
                patch.object(runner.group_context, "iter_records", return_value=[]),
                patch.object(runner.group_context, "latest_message", return_value=None),
                patch.object(runner, "_group_archive_enabled", return_value=True),
                patch.object(runner.rooms, "is_allowed", return_value=True),
                patch.object(runner, "_resolve_room_mode", return_value=("normal", False)),
                patch.object(runner, "_known_forum", return_value=False),
                patch.object(runner, "_media_tag", return_value=""),
                patch.object(runner, "_record_life_message_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner, "_life_source_persisted", return_value=False),
                patch.object(runner, "_persist_group_wake_state_offloop",
                             AsyncMock(return_value=True)),
                patch.object(runner.telegram_followups.LEDGER, "revise_response",
                             return_value=None),
                patch.object(runner.bufstore, "meta_update"),
                patch.object(runner.memory_life, "note_message_revision",
                             return_value={"matched": False}),
                patch.object(runner, "_sync_buffer_from_hot", return_value=False),
                patch.object(runner, "_revise_recent_message"),
                patch.object(runner, "_note_inflight_edit", return_value=None),
                patch.object(runner, "_meta", {}),
                patch.object(runner, "_room_policy_for_state", return_value={}),
                patch.object(runner, "_route_from_state",
                             return_value=runner.telegram_topics.TopicRoute(PASS_CHAT, None)),
                patch.object(runner, "_arm"),
            ):
                stack.enter_context(patcher)
            observe = stack.enter_context(patch.object(
                runner.group_context, "observe_message", return_value=True))
            recovery = asyncio.create_task(runner._restore_group_wakes_after_restart())
            self.assertTrue(await asyncio.to_thread(entered.wait, 2.0))
            edit = asyncio.create_task(runner.on_edited(new_waiting))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            captured_before_release = dict(runner._revision_reception_orders)
            release.set()
            await recovery
            await asyncio.wait_for(edit, timeout=2.0)

        self.assertEqual(captured_before_release, {},
                         "edit captured an order before restored durable evidence was ready")
        self.assertEqual(observe.call_args.kwargs["revision_order"], 6)
        live = self.slot.get(PASS_CHAT) or self.waiting[PASS_CHAT]
        self.assertEqual(live.inbound_text, "новая правка")
        self.assertEqual(live.revision_order, 6)

    async def test_startup_recovery_merges_instead_of_overwriting_fresh_intake(self):
        state_dir = self.root / "memory/.state"
        self.put(_event(10, text="старый pending"))
        with patch.object(runner.bufstore, "STATE_DIR", state_dir):
            self.assertTrue(runner._persist_group_wake_state(force=True))
        self.slot.clear()
        self.waiting.clear()
        self.put(_event(11, text="свежее входящее"))
        with patch.object(runner.bufstore, "STATE_DIR", state_dir), \
                patch.object(runner, "_meta", {}), \
                patch.object(runner, "_room_policy_for_state", return_value={}), \
                patch.object(runner, "_route_from_state",
                             return_value=runner.telegram_topics.TopicRoute(PLACE, None)), \
                patch.object(runner, "_arm") as arm:
            chats = await runner._restore_group_wakes_after_restart()
        self.assertEqual(chats, (PLACE,))
        self.assertEqual(self.slot[PLACE].message_id, 11,
                         "restore не заменяет свежий #11 старым #10")
        self.assertEqual(_ids(self.slot[PLACE].also_addressed), [10],
                         "старый pending тоже сохранён")
        arm.assert_called_once_with(PLACE)


if __name__ == "__main__":
    unittest.main()
