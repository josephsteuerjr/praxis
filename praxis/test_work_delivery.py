"""Continuity reports exercise the actual runner and disk outbox, with no network."""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("PRAXIS_TEST", "1")

import mtproto_runner as runner
import run_manager
import telegram_outbox
import work_cases
import work_delivery
import work_store
from run_context import RunContext


class WorkDelivery(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.box = telegram_outbox.TelegramOutbox(root / "outbox")
        self.manager = run_manager.RunManager(root)
        self.enterContext(patch.object(runner.agent, '_runs', lambda: self.manager))
        self.category = self.enterContext(patch.object(runner.agent.social, 'category', return_value='known'))
        self.wire = []
        self.owner = 42
        self.frozen = False
        self.connected = True
        self.timeout = False
        self.enterContext(patch.dict(os.environ, PRAXIS_CONTINUITY="1"))
        self.enterContext(patch.object(work_store, "BASE", root))
        self.enterContext(patch.multiple(
            runner, _DIRECT_OUTBOX=self.box, _DIRECT_OUTBOX_RECOVERY={},
            _DIRECT_OUTBOX_RECONCILED=set(), _DIRECT_OUTBOX_HELD={},
            _SHUTDOWN=asyncio.Event(), _EXPECT_DISCONNECT=asyncio.Event(),
            client=SimpleNamespace(send_message=self.send, is_connected=lambda: self.connected),
            _owner_dm=lambda: (self.owner, "test"), _resolve_entity=self.resolve,
        ))
        self.enterContext(patch.object(runner.rooms, "is_frozen", lambda *a, **k: self.frozen))
        self.enterContext(patch.object(runner.addressed_replies, "record_outbox"))
        self.generic_notice = self.enterContext(patch.object(runner, "_announce_direct_outbox_dead_letter"))

    async def resolve(self, peer):
        return peer

    async def send(self, peer, text, *, reply_to):
        self.wire.append((peer, reply_to, text))
        if self.timeout:
            raise TimeoutError("fixture: acceptance was not observed")
        return SimpleNamespace(id=700)

    def prepare_case(self, *, slot="", peer=42, scope="owner"):
        ctx = RunContext.create(kind="chat_turn", goal="Private work", principal_id=str(peer),
                                scope=scope, origin_chat_id=peer, delivery_chat_id=peer,
                                origin_message_ids=[7, 9])
        self.manager.create(ctx, 'DM')
        self.manager.transition(ctx.run_id, 'running')
        self.manager.transition(ctx.run_id, 'done')
        row = work_cases.execute(ctx, "accept", slot=slot, goal="Review the draft", next_move="Check it",
                                 wait_for="message", reply_to=6, report_required=True)
        return work_cases.execute(ctx, "finish", work_id=row["id"], revision=row["revision"],
                                  evidence="Verified result", report_text="Draft checks passed.")

    def card(self, row):
        return work_store.card(row["id"], include_body=False)

    def report(self, row):
        return self.card(row)["continuity"]["report"]

    def key(self, row):
        return work_delivery.PREFIX + row["id"]

    def drive(self):
        asyncio.run(work_delivery.tick(runner))

    def test_exact_origin_reply_and_durable_receipt(self):
        row = self.prepare_case()
        self.drive()
        self.drive()
        self.assertEqual(self.wire, [(42, 9, "Draft checks passed.")])  # not the event filter (6)
        self.assertEqual(self.card(row)["status"], "done")
        entry = self.box.get(self.key(row))
        report = self.report(row)
        self.assertEqual(report["state"], "accepted")
        self.assertEqual(report["receipt"], entry["receipt"])
        self.assertEqual(report["receipt"], {"message_id": 700, "random_id": entry["random_id"]})
        self.assertEqual(report["attempt_event_id"], entry["attempt_event_id"])

    def test_timeout_and_restart_only_reconcile(self):
        row = self.prepare_case()
        self.timeout = True
        self.drive()
        self.assertEqual(self.report(row)["state"], "unknown")
        self.assertEqual(self.card(row)["status"], "verifying")
        key = self.key(row)
        self.assertEqual(self.box.get(key)["state"], "in_flight")
        restarted = telegram_outbox.TelegramOutbox(self.box.root)
        restarted.recover()
        with patch.object(runner, "_DIRECT_OUTBOX", restarted), patch.object(runner, "_DIRECT_OUTBOX_RECOVERY", {}):
            asyncio.run(runner._direct_outbox_once())
            self.drive()
            self.assertEqual(len(self.wire), 1)
            self.assertEqual(self.report(row)["state"], "unknown")
            # The receipt survives disabling continuity and settles after re-enabling it.
            restarted.mark_accepted(key, message_id=702)
            with patch.dict(os.environ, PRAXIS_CONTINUITY="0"):
                self.drive()
                self.assertEqual(self.report(row)["state"], "unknown")
            asyncio.run(runner._direct_outbox_once())
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.card(row)["status"], "done")
        self.assertEqual(self.report(row)["receipt"]["message_id"], 702)

    def test_receipt_write_succeeds_before_projection_crash(self):
        row = self.prepare_case()
        with patch.object(work_delivery, "reconcile", side_effect=OSError("projection stopped")):
            self.drive()
        self.assertEqual(self.report(row)["state"], "unknown")
        self.assertEqual(self.box.get(self.key(row))["state"], "accepted")
        runner._SHUTDOWN.set()
        self.connected = False
        self.drive()  # No new sends, but an exact receipt can still settle.
        self.assertEqual(self.card(row)["status"], "done")
        self.assertEqual(len(self.wire), 1)

    def test_owner_rebound_after_prepare_does_not_send_or_reroute(self):
        row = self.prepare_case()

        async def change_owner(peer):
            self.owner = 43
            return peer

        with patch.object(runner, "_resolve_entity", change_owner):
            self.drive()
        self.assertEqual(self.wire, [])
        self.assertEqual(self.report(row)["state"], "queued")
        self.assertEqual(self.box.get(self.key(row))["state"], "pending")
        self.owner = 42
        self.drive()
        self.assertEqual(self.wire, [(42, 9, "Draft checks passed.")])

    def test_same_key_wrong_intent_holds_only_that_case(self):
        bad = self.prepare_case(slot="bad")
        good = self.prepare_case(scope="known", peer=44)
        key = self.key(bad)
        self.box.prepare_text(key, peer_id=43, reply_to=9, text="Draft checks passed.",
                              run_id="schedule:" + key, call_id="report", purpose=work_delivery.PURPOSE)
        self.drive()
        asyncio.run(runner._direct_outbox_once())
        self.assertEqual(self.wire, [(44, 9, "Draft checks passed.")])
        self.assertEqual(self.report(bad)["state"], "ready")
        self.assertEqual(self.card(good)["status"], "done")
        stranger = self.box.dead_letter(key, "fixture", settle=True)
        self.assertTrue(runner._settle_direct_outbox_dead_letter(stranger, "fixture", outbox=self.box))
        self.generic_notice.assert_not_called()

    def test_disabled_and_frozen_do_not_prepare(self):
        row = self.prepare_case()
        with patch.dict(os.environ, PRAXIS_CONTINUITY="0"):
            self.drive()
        self.assertIsNone(self.box.get(self.key(row)))
        self.frozen = True
        self.drive()
        self.assertIsNone(self.box.get(self.key(row)))
        self.frozen = False
        work_cases.update(row['id'], lambda current: current.update(frozen_by_her=True))
        self.drive()
        self.assertIsNone(self.box.get(self.key(row)))
        self.assertEqual(self.wire, [])
        work_cases.update(row['id'], lambda current: current.update(frozen_by_her=False))
        self.drive()
        self.assertEqual(len(self.wire), 1)

    def test_disconnect_and_reconnect_hold_before_prepare(self):
        row = self.prepare_case()
        runner._EXPECT_DISCONNECT.set()  # Client still connected at window start.
        self.drive()
        self.assertIsNone(self.box.get(self.key(row)))
        runner._EXPECT_DISCONNECT.clear()
        self.connected = False  # Ordinary connection loss outside a window.
        self.drive()
        self.assertIsNone(self.box.get(self.key(row)))
        self.connected = True
        self.drive()
        self.assertEqual(self.wire, [(42, 9, 'Draft checks passed.')])

    def test_cached_peer_is_not_permission_to_send_offline(self):
        row = self.prepare_case()

        async def cached(peer):
            self.connected = False
            return peer

        with patch.object(runner, '_resolve_entity', cached):
            self.drive()
        self.assertFalse(self.wire)
        self.assertEqual(self.report(row)['state'], 'queued')
        entry = self.box.get(self.key(row))
        self.assertEqual((entry['state'], entry['attempts']), ('pending', 0))
        self.connected = True
        self.drive()
        self.drive()
        self.assertEqual(self.wire, [(42, 9, 'Draft checks passed.')])

    def test_stop_after_last_async_door_is_checked_inside_claim(self):
        row = self.prepare_case()
        claim = work_delivery.claim_transport
        panic = work_store.BASE / 'memory/.panic'
        pause = work_store.BASE / 'memory/.control/autonomy-paused.json'
        pause.parent.mkdir(exist_ok=True)
        for stop, resume in ((panic.touch, panic.unlink), (pause.touch, pause.unlink),
                             (runner._SHUTDOWN.set, runner._SHUTDOWN.clear),
                             (runner._EXPECT_DISCONNECT.set, runner._EXPECT_DISCONNECT.clear)):
            def stop_then_claim(*args, **kw):
                stop()
                claim(*args, **kw)

            with patch.object(work_delivery, 'claim_transport', stop_then_claim):
                self.drive()
            resume()
            self.assertFalse(self.wire)
            self.assertEqual(self.report(row)['state'], 'queued')
            entry = self.box.get(self.key(row))
            self.assertEqual((entry['state'], entry['attempts']), ('pending', 0))
        self.drive()
        self.drive()
        self.assertEqual(len(self.wire), 1)

    def test_pre_wire_cancel_and_authority_change(self):
        row = self.prepare_case(scope='known', peer=44)
        async def change(peer):
            self.category.return_value = 'unknown'
            return peer
        with patch.object(runner, '_resolve_entity', change):
            self.drive()
        self.assertFalse(self.wire)
        self.assertEqual(self.report(row)['state'], 'queued')
        case = self.card(row)
        origin = self.manager.context(case['continuity']['source']['run_id'])
        work_cases.execute(origin, 'cancel', work_id=row['id'], revision=case['revision'])
        self.category.return_value = 'known'
        self.drive()
        asyncio.run(runner._direct_outbox_once())
        self.assertFalse(self.wire)
        self.assertEqual(self.report(row)['state'], 'withdrawn')

    def test_timeout_before_rpc_can_recover_first_attempt(self):
        row = self.prepare_case()
        async def stall(peer):
            await asyncio.sleep(90)
        real_wait = asyncio.wait_for
        async def short(aw, timeout):
            return await real_wait(aw, 0.3)
        with patch.object(runner, '_resolve_entity', stall), patch.object(asyncio, 'wait_for', short):
            self.drive()
        self.assertEqual(self.report(row)['state'], 'queued')
        self.assertFalse(self.wire)
        self.assertIn(self.key(row), runner._DIRECT_OUTBOX_RECOVERY)
        asyncio.run(runner._direct_outbox_once())
        self.drive()
        self.drive()
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.report(row)['state'], 'accepted')
